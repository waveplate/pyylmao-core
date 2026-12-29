"""Prepare enabled command packages and their dependencies before import."""

import hashlib
import json
import logging
import os
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

from .command_install import (
    clone_repository,
    command_name,
    install_from_checkout,
    repository_path,
)
from .sysdeps import (
    find_outdated_git_requirements,
    install_directory_dependencies,
    read_system_requirements,
)

logger = logging.getLogger(__name__)


def enabled_commands(config: dict) -> list[str]:
    names = config.get("enabled", [])
    if isinstance(names, dict):
        names = [name for name, enabled in names.items() if enabled]
    if not isinstance(names, list):
        return []
    return list(dict.fromkeys(name for name in names if isinstance(name, str)))


def _install_requirements(command: Path) -> None:
    requirements = command / "requirements.txt"
    req_bytes = requirements.read_bytes() if requirements.is_file() else b""
    has_py_reqs = any(
        line.strip() and not line.lstrip().startswith(b"#")
        for line in req_bytes.splitlines()
    )
    sys_pkgs = read_system_requirements(command)
    if not has_py_reqs and not sys_pkgs:
        return

    environment = Path(os.environ.get("PYYLMAO_VENV", sys.prefix))
    stamp = environment / ".pyylmao-command-dependencies" / command.name
    core_stamp = environment / ".pyylmao-dependencies.sha256"
    fingerprint_input = (
        req_bytes
        + b"\0sys:"
        + ",".join(sys_pkgs).encode("utf-8")
        + (core_stamp.read_bytes() if core_stamp.is_file() else b"")
    )
    digest = hashlib.sha256(fingerprint_input).hexdigest()
    stamp_matches = stamp.is_file() and stamp.read_text(encoding="utf-8") == digest

    resolved_git, outdated_git = find_outdated_git_requirements(requirements)
    if stamp_matches and not outdated_git:
        return
    if outdated_git:
        logger.info(
            "Updating git dependencies for command %s: %s",
            command.name,
            ", ".join(r.package or r.repo_url for r in outdated_git),
        )
    else:
        logger.info("Installing dependencies for command %s", command.name)
    try:
        install_directory_dependencies(
            command,
            reinstall_packages=[r.package for r in outdated_git if r.package],
            reinstall_specs=[r.raw_spec for r in outdated_git],
        )
    except subprocess.CalledProcessError as error:
        raise ValueError(f"dependency installation failed (exit {error.returncode})") from error
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text(digest, encoding="utf-8")


def _read_repositories(config):
    sources = config.get("command_repositories", [])
    if not isinstance(sources, list):
        logger.warning("command_repositories must be a list")
        return
    for index, source in enumerate(sources, start=1):
        if isinstance(source, str):
            source = {"url": source}
        try:
            url = source["url"]
            ref = source.get("ref", "HEAD")
            path = repository_path(source.get("path", "commands"))
            if not isinstance(url, str) or not url.strip() or not isinstance(ref, str) or not ref:
                raise ValueError("url and ref must be nonempty strings")
        except (KeyError, TypeError, ValueError) as error:
            logger.warning("Skipping invalid command repository %d (%s)", index, error)
            continue
        yield index, url, ref, path


def prepare_commands(home: Path, config: dict) -> dict[str, str]:
    """Fetch missing enabled commands and return the failures by command name."""
    home = home.resolve()
    commands_dir = home / "src" / "commands"
    repositories = list(_read_repositories(config))
    checkouts = {}
    finished = {}
    visiting = set()

    with tempfile.TemporaryDirectory(prefix="pybot-command-repos-") as temporary:
        def find_command(name: str, path: Path) -> None:
            if (path / "__init__.py").is_file():
                return
            unavailable = []
            for index, url, ref, root in repositories:
                if index not in checkouts:
                    checkout = Path(temporary) / str(index)
                    try:
                        revision = clone_repository(url, ref, checkout, cwd=home, unattended=True)
                        checkouts[index] = (checkout, revision)
                    except (OSError, subprocess.SubprocessError, ValueError) as error:
                        logger.warning("Unable to fetch command repository %d (%s)", index, type(error).__name__)
                        checkouts[index] = None
                fetched = checkouts[index]
                if fetched is None:
                    unavailable.append(str(index))
                    continue
                checkout, revision = fetched
                source = root / name
                candidate = subprocess.run(
                    ["git", "cat-file", "-t", f"{revision}:{source.as_posix()}"],
                    cwd=checkout, capture_output=True, text=True,
                )
                if candidate.stdout.strip() != "tree":
                    continue
                install_from_checkout(checkout, revision, source, path, install_dependencies=False)
                logger.info("Installed command %s from repository %d at %s", name, index, revision)
                return
            if not repositories:
                raise ValueError("missing from src/commands and no command repositories are configured")
            message = "missing from src/commands and the available command repositories"
            if unavailable:
                message += f" (repositories {', '.join(unavailable)} could not be fetched)"
            raise ValueError(message)

        def prepare(name: str) -> None:
            if name in visiting:
                raise ValueError(f"cyclic command dependency involving {name}")
            if name in finished:
                if finished[name]:
                    raise ValueError(finished[name])
                return
            visiting.add(name)
            try:
                path = commands_dir / command_name(name)
                find_command(name, path)
                manifest = path / "_command_dependencies.json"
                if manifest.is_file():
                    dependencies = json.loads(manifest.read_text(encoding="utf-8"))
                    if not isinstance(dependencies, list):
                        raise ValueError("_command_dependencies.json must contain a list of command names")
                    for dependency in dependencies:
                        dependency = command_name(dependency)
                        try:
                            prepare(dependency)
                        except ValueError as error:
                            raise ValueError(f"requires {dependency}: {error}") from error
                _install_requirements(path)
            except (OSError, subprocess.SubprocessError, ValueError, SyntaxError, tarfile.TarError) as error:
                finished[name] = str(error)
                raise ValueError(finished[name]) from error
            else:
                finished[name] = None
            finally:
                visiting.remove(name)

        failures = {}
        for name in enabled_commands(config):
            try:
                prepare(name)
            except ValueError as error:
                failures[name] = str(error)
        return failures


def write_status(home: Path, loaded: list[str], failures: dict[str, str]) -> None:
    data = Path(os.environ.get("PYYLMAO_DATA_DIR") or home / "data")
    if not data.is_absolute():
        data = home / data
    data.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=data, prefix=".command-status-", delete=False
    ) as output:
        temporary = Path(output.name)
        json.dump({"loaded": loaded, "failed": failures}, output, indent=2)
        output.write("\n")
    temporary.replace(data / "command-status.json")
