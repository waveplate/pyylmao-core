"""Install a Pybot command directory from a Git repository."""

import argparse
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path, PurePosixPath


def command_name(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value):
        raise ValueError("Command names must start with a letter or underscore and contain only letters, digits, or underscores")
    return value


def repository_path(value: str) -> PurePosixPath:
    source = PurePosixPath(value)
    if source.is_absolute() or ".." in source.parts or "\\" in value:
        raise ValueError("The command path must be relative to the repository root")
    return source


def _resolve_revision(repo: Path, ref: str) -> str:
    candidates = [ref, f"refs/remotes/origin/{ref.removeprefix('refs/heads/')}"]
    for candidate in candidates:
        result = subprocess.run(
            ["git", "rev-parse", "--verify", "--end-of-options", f"{candidate}^{{commit}}"],
            cwd=repo,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        if result.returncode == 0:
            return result.stdout.strip()
    raise ValueError(f"Git ref {ref!r} was not found in the repository")


def clone_repository(repository: str, ref: str, repo: Path, *, cwd=None, unattended=False) -> str:
    options = ["--depth=1"] if unattended and ref == "HEAD" else []
    subprocess.run(
        ["git", "clone", "--quiet", "--no-checkout", *options, "--", repository, str(repo)],
        cwd=cwd, check=True,
        timeout=90 if unattended else None,
        stderr=subprocess.PIPE if unattended else None,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"} if unattended else None,
    )
    return _resolve_revision(repo, ref)


def install_from_checkout(
    repo: Path, revision: str, source: PurePosixPath, destination: Path, *,
    install_dependencies: bool,
) -> None:
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"Command already exists at {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix=".install-", dir=destination.parent) as tmp:
        staging = Path(tmp)
        package = staging / "command"
        archive_file = staging / "command.tar"
        tree = f"{revision}:{source.as_posix()}" if source.parts else revision
        package.mkdir()
        with archive_file.open("wb") as output:
            subprocess.run(["git", "archive", "--format=tar", tree], cwd=repo, stdout=output, check=True)
        with tarfile.open(archive_file) as archive:
            archive.extractall(package, filter="data")

        entry_file = package / "__init__.py"
        requirements = package / "requirements.txt"
        if not entry_file.is_file() or not requirements.is_file():
            raise ValueError("The selected directory must contain __init__.py and requirements.txt")
        compile(entry_file.read_bytes(), str(entry_file), "exec")
        defaults = package / "_kv_initial.json"
        if defaults.exists() and not isinstance(json.loads(defaults.read_text(encoding="utf-8")), dict):
            raise ValueError("_kv_initial.json must contain a JSON object")

        if install_dependencies:
            subprocess.run(
                [sys.executable, "-m", "pip", "install", "-r", "requirements.txt"],
                cwd=package,
                check=True,
            )

        if destination.exists() or destination.is_symlink():
            raise FileExistsError(f"Command already exists at {destination}")
        package.rename(destination)


def install_command(
    home: Path,
    name: str,
    repository: str,
    ref: str = "HEAD",
    source_path: str = ".",
    *,
    install_dependencies: bool = True,
) -> str:
    source = repository_path(source_path)
    destination = home.resolve() / "src" / "commands" / command_name(name)
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"Command already exists at {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="pybot-command-repo-") as tmp:
        repo = Path(tmp) / "repository"
        revision = clone_repository(repository, ref, repo)
        install_from_checkout(repo, revision, source, destination, install_dependencies=install_dependencies)

    return revision


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="action", required=True)
    install = subparsers.add_parser("install", help="install a command from a Git repository")
    install.add_argument("name", help="command name used in config.json and KV")
    install.add_argument("repository", help="Git URL or local repository path")
    install.add_argument("--ref", default="HEAD", help="branch, tag, or commit (default: remote HEAD)")
    install.add_argument("--path", default=".", help="command directory within the repository")
    sync = subparsers.add_parser("sync", help="prepare the enabled commands in config.json")
    for subparser in (install, sync):
        subparser.add_argument(
            "--home", type=Path, default=Path(os.environ.get("PYYLMAO_HOME", ".")),
            help="Pybot checkout (default: PYYLMAO_HOME or working directory)",
        )
    install.add_argument("--skip-dependencies", action="store_true", help="use already installed dependencies")
    args = parser.parse_args()

    try:
        if args.action == "sync":
            from .command_repositories import enabled_commands, prepare_commands

            config = json.loads((args.home / "config.json").read_text(encoding="utf-8"))
            if not isinstance(config, dict):
                raise ValueError("config.json must contain a JSON object")
            failures = prepare_commands(args.home, config)
            for name in enabled_commands(config):
                print(f"{name}: {failures.get(name, 'ready to load')}")
            parser.exit(int(bool(failures)))
        revision = install_command(
            args.home, args.name, args.repository, args.ref, args.path,
            install_dependencies=not args.skip_dependencies,
        )
    except subprocess.CalledProcessError as exc:
        parser.exit(1, f"Command installation failed ({Path(exc.cmd[0]).name}, exit {exc.returncode}).\n")
    except (OSError, ValueError, SyntaxError, tarfile.TarError) as exc:
        parser.exit(1, f"Command installation failed. {exc}\n")
    print(f"Installed {args.name} at {revision}. Add {args.name!r} to enabled in config.json to load it.")


if __name__ == "__main__":
    main()
