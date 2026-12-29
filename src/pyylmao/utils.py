from __future__ import annotations
import os
import io
import re
import sys
import ast
import importlib.util
import json
import time
import inspect
import logging
import tempfile
import subprocess
import asyncio
from typing import Optional, Dict, Any, List, Callable, Union, overload

from pyylmao.config import BASE_DIR, VENV_DIR, get_config, load_config, toggle_command
from pyylmao.loader import block_unprepared_commands, commands, handlers, load_commands, load_handlers, reload_modules, reload_handlers
from pyylmao.connector import _get_connection
from pyylmao.runner import list_running_commands, kill_running_command, run_eval
from pyylmao.routing import _get_rate_limiter, bind_output, _get_sink
from pipreqs.pipreqs import get_all_imports

logger = logging.getLogger(__name__)

# ─── Globals ─────────────────────────────────────────────────────────────────

config = get_config()

if not BASE_DIR:
    raise Exception("PYYLMAO_HOME not set")

def _safe_irc_text(obj):
    """
    Return a UTF-8 safe string for IRC.
    Replaces invalid Unicode with U+FFFD.
    """
    try:
        if isinstance(obj, bytes):
            return obj.decode("utf-8", errors="replace")
        return str(obj).encode("utf-8", errors="replace").decode("utf-8")
    except Exception:
        return "<invalid text>"

def cmd_entrypoint_path(cmd: str, check_exists=False) -> str:
    cmd_path = os.path.join(BASE_DIR, 'src', 'commands', cmd, '__init__.py')
    if check_exists:
        if not os.path.isdir(os.path.dirname(cmd_path)):
            raise FileNotFoundError(f"Command directory does not exist: {os.path.dirname(cmd_path)}")
        if not os.path.isfile(cmd_path):
            raise FileNotFoundError(f"Command entrypoint does not exist: {cmd_path}")
    return cmd_path

def pattern_from_text(code: str, varname: str = "pattern") -> str:
    try:
        tree = ast.parse(code)
    except Exception:
        return ""
    
    # 1. Search inside llm.Toolbox subclasses first
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            is_toolbox = False
            for base in node.bases:
                if isinstance(base, ast.Attribute) and base.attr == "Toolbox":
                    if isinstance(base.value, ast.Name) and base.value.id == "llm":
                        is_toolbox = True
                elif isinstance(base, ast.Name) and base.id == "Toolbox":
                    is_toolbox = True
            if is_toolbox:
                for subnode in node.body:
                    if isinstance(subnode, ast.Assign):
                        if any(isinstance(t, ast.Name) and t.id == varname for t in subnode.targets):
                            if isinstance(subnode.value, ast.Constant) and isinstance(subnode.value.value, str):
                                return subnode.value.value

    # 2. Fallback to module-level pattern
    for node in tree.body:
        if isinstance(node, ast.Assign):
            if any(isinstance(t, ast.Name) and t.id == varname for t in node.targets):
                if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                    return node.value.value
    return ""

def pattern_from_file(filepath: str, varname: str = "pattern") -> str:
    with open(filepath, encoding="utf-8") as f:
        src = f.read()
    return pattern_from_text(src, varname)

def revise_pattern(cmd: str, new_pattern: str) -> bool:
    if not cmd or not new_pattern:
        raise ValueError("Command name and pattern cannot be empty")

    filepath = cmd_entrypoint_path(cmd)
    re.compile(new_pattern)

    with open(filepath, 'r', encoding='utf-8') as f:
        code = f.read()

    tree = ast.parse(code)
    found = False
    
    # 1. Search inside llm.Toolbox subclasses first
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            is_toolbox = False
            for base in node.bases:
                if isinstance(base, ast.Attribute) and base.attr == "Toolbox":
                    if isinstance(base.value, ast.Name) and base.value.id == "llm":
                        is_toolbox = True
                elif isinstance(base, ast.Name) and base.id == "Toolbox":
                    is_toolbox = True
            if is_toolbox:
                for subnode in node.body:
                    if isinstance(subnode, ast.Assign):
                        for target in subnode.targets:
                            if isinstance(target, ast.Name) and target.id == "pattern":
                                subnode.value = ast.Constant(value=new_pattern)
                                found = True
                                break
                    if found:
                        break
        if found:
            break

    # 2. Fallback to module-level pattern if not found in toolbox classes
    if not found:
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "pattern":
                        node.value = ast.Constant(value=new_pattern)
                        found = True
                        break
            if found:
                break

    if not found:
        raise NameError(f"`pattern` variable not found in command code")

    new_code = ast.unparse(tree)
    with open(filepath, 'w', encoding='utf-8') as f:
        f.write(new_code)

    try:
        git_commit_command(cmd, f"Revise pattern to {new_pattern}")
    except Exception as e:
        logger.error(f"Failed to commit pattern revision for {cmd}: {e}")

    return True

def has_valid_entrypoint(text: str, strict=True) -> bool:
    required_args = ["args"]
    strict_args = ["args", "channel", "nickname", "username", "hostname"]

    try:
        tree = ast.parse(text)
    except Exception:
        return False

    # 1. Check for Toolbox subclass
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            is_toolbox = False
            for base in node.bases:
                if isinstance(base, ast.Attribute) and base.attr == "Toolbox":
                    if isinstance(base.value, ast.Name) and base.value.id == "llm":
                        is_toolbox = True
                elif isinstance(base, ast.Name) and base.id == "Toolbox":
                    is_toolbox = True
            if is_toolbox:
                return True

    # 2. Check for legacy entrypoint function
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "entrypoint":
            arg_names = [arg.arg for arg in node.args.args]
            has_varargs = node.args.vararg is not None
            has_varkw = node.args.kwarg is not None

            if strict:
                if arg_names == strict_args: return True
                if arg_names == required_args and has_varkw: return True
                if arg_names == required_args and has_varargs: return True
                if arg_names[:1] == required_args and (has_varargs or has_varkw): return True
                return False
            else:
                if arg_names[:1] == required_args: return True
    return False

def get_last_error(command_name=None):
    try:
        with open('bot.log', 'r') as log_file:
            lines = log_file.readlines()
    except FileNotFoundError:
        return "Log file not found."

    for line in reversed(lines):
        if 'ERROR' in line and '***' in line:
            start = line.index('***') + 3
            end = line.index('***', start)
            log_command = line[start:end]
            if command_name is None or log_command == command_name:
                return line[line.index('***', end) + 3:].strip()
    return None

def get_requirements(code: str) -> list:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_filepath = os.path.join(temp_dir, "__init__.py")
        with open(temp_filepath, "w", encoding="utf-8") as temp_file:
            temp_file.write(code)
    return get_all_imports(temp_filepath)

def ensure_packages(code: Optional[str] = None, packages: List[str] = []):
    if not code and not packages: return {}
    results = {}
    
    if code:
        try:
            requirements = get_requirements(code)
            packages = list(set(packages + requirements))
        except Exception as e:
            logger.error(f"Error checking code dependencies: {e}")
            return {}

    for pkg in packages:
        result = {"status": "unknown"}
        try:
            if pkg in sys.modules or importlib.util.find_spec(pkg):
                result["status"] = "exists"
            else:
                from pyylmao.sysdeps import PYTHON_TO_APT_PACKAGES, ensure_system_packages, pip_install_command
                try:
                    sys_pkgs = PYTHON_TO_APT_PACKAGES.get(pkg.strip().lower().replace("_", "-"), ())
                    if sys_pkgs:
                        ensure_system_packages(sys_pkgs)
                    subprocess.check_call(pip_install_command(pkg))
                    if importlib.util.find_spec(pkg):
                        result["status"] = "installed"
                    else:
                        result["status"] = "failed"
                        result["exception"] = "Installed but not importable"
                except Exception as e:
                    result["status"] = "failed"
                    result["exception"] = str(e)
        except Exception as e:
            result["exception"] = str(e)
        results[pkg] = result
    return results

def create_command(command_name, pattern, code):
    ensure_packages(code)
    filepath = os.path.join(BASE_DIR, 'src', "commands", command_name, "__init__.py")
    os.makedirs(os.path.dirname(filepath), exist_ok=True)
    with open(filepath, 'w') as f:
        header = f"pattern = r'{pattern}'\n\n" if pattern else ''
        f.write(header + code)
    
    # Automatically commit via git
    try:
        git_commit_command(command_name, f"Create command {command_name}")
    except Exception as e:
        logger.error(f"Failed to commit creation of {command_name}: {e}")

    load_commands(command_names=None)
    toggle_command(command_name, True)
    print(f"Created \x02{command_name}\x02 with trigger: {pattern}")

def git_env() -> Dict[str, str]:
    """Return an environment dictionary overriding git author and committer variables to guarantee commits succeed without local/global config."""
    env = os.environ.copy()
    env["GIT_AUTHOR_NAME"] = "pyylmao"
    env["GIT_AUTHOR_EMAIL"] = "bot@pyylmao.irc"
    env["GIT_COMMITTER_NAME"] = "pyylmao"
    env["GIT_COMMITTER_EMAIL"] = "bot@pyylmao.irc"
    return env

def git_init_if_needed(command_name: str) -> None:
    """Initialize a git repository under src/commands/{command_name} if not present."""
    commands_dir = os.path.join(BASE_DIR, 'src', 'commands', command_name)
    git_dir = os.path.join(commands_dir, '.git')
    
    os.makedirs(commands_dir, exist_ok=True)
    is_new = not os.path.isdir(git_dir)
    
    if is_new:
        logger.info(f"Initializing git repository in {commands_dir}")
        try:
            subprocess.run(["git", "init"], cwd=commands_dir, check=True, capture_output=True)
        except Exception as e:
            logger.error(f"Failed to initialize git repository in {commands_dir}: {e}")
            raise

    # Runtime KV snapshots may contain credentials and user data. Keep them,
    # along with generated Python files, out of every independent command repo.
    gitignore_path = os.path.join(commands_dir, '.gitignore')
    ignore_rules = [
        "__pycache__/",
        "*.py[cod]",
        ".pytest_cache/",
        ".mypy_cache/",
        ".ruff_cache/",
        "_kv.json",
    ]
    existing_rules = []
    if os.path.exists(gitignore_path):
        with open(gitignore_path, encoding='utf-8') as f:
            existing_rules = f.read().splitlines()
    missing_rules = [rule for rule in ignore_rules if rule not in existing_rules]
    if missing_rules:
        with open(gitignore_path, 'a', encoding='utf-8') as f:
            if existing_rules and existing_rules[-1] != "":
                f.write("\n")
            f.write("\n".join(missing_rules) + "\n")

    # Always ensure user.name and user.email are set locally for the repository so commits succeed under the bot identity
    try:
        res = subprocess.run(["git", "config", "--local", "user.name"], cwd=commands_dir, capture_output=True, text=True)
        if res.stdout.strip() != "pyylmao":
            logger.info(f"Setting local git user.name and user.email for command '{command_name}' repo to pyylmao")
            subprocess.run(["git", "config", "--local", "user.name", "pyylmao"], cwd=commands_dir, check=True)
            subprocess.run(["git", "config", "--local", "user.email", "bot@pyylmao.irc"], cwd=commands_dir, check=True)
    except Exception as e:
        logger.warning(f"Failed to ensure git user configuration: {e}")

    if is_new:
        try:
            init_file = "__init__.py"
            if os.path.exists(os.path.join(commands_dir, init_file)):
                subprocess.run(["git", "add", init_file], cwd=commands_dir, check=True, capture_output=True)
            gitignore_file = ".gitignore"
            if os.path.exists(os.path.join(commands_dir, gitignore_file)):
                subprocess.run(["git", "add", gitignore_file], cwd=commands_dir, check=True, capture_output=True)
            subprocess.run(["git", "commit", "--allow-empty", "-m", f"Initial commit of command {command_name}"], cwd=commands_dir, check=True, capture_output=True, env=git_env())
        except Exception as e:
            logger.error(f"Failed to create initial commit in {commands_dir}: {e}")
            raise

def git_commit_command(command_name: str, message: str, *, filename: Optional[str] = None) -> None:
    """Commit one file when specified, or the command directory otherwise."""
    commands_dir = os.path.join(BASE_DIR, 'src', 'commands', command_name)
    if filename is None or not os.path.exists(os.path.join(commands_dir, '.git')):
        git_init_if_needed(command_name)
    
    if not os.path.isdir(commands_dir):
        logger.error(f"Cannot commit command '{command_name}': directory {commands_dir} does not exist.")
        return

    try:
        add = ["--all"] if filename is None else ["--intent-to-add", "--", filename]
        paths = [] if filename is None else ["--only", "--", filename]
        subprocess.run(["git", "add", *add], cwd=commands_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", message, *paths], cwd=commands_dir, check=True, capture_output=True, env=git_env())
        logger.info(f"Committed changes for '{command_name}' with message: {message}")
    except subprocess.CalledProcessError as e:
        stdout = e.stdout.decode('utf-8', errors='replace') if e.stdout else ""
        stderr = e.stderr.decode('utf-8', errors='replace') if e.stderr else ""
        output_str = stdout + "\n" + stderr
        if "nothing to commit" in output_str or "no changes added to commit" in output_str or "working tree clean" in output_str or "nothing added to commit" in output_str:
            logger.info(f"No changes to commit for '{command_name}'.")
        else:
            logger.error(f"Failed to commit changes for '{command_name}': {output_str}")
            raise

def git_get_command_revisions(command_name: str) -> List[Dict[str, str]]:
    """Retrieve commit history for a command's __init__.py file."""
    git_init_if_needed(command_name)
    commands_dir = os.path.join(BASE_DIR, 'src', 'commands', command_name)
    command_path = '__init__.py'
    
    try:
        cmd = ["git", "log", "--pretty=format:%H|%an|%ad|%s", "--date=iso-strict", "--", command_path]
        res = subprocess.run(cmd, cwd=commands_dir, check=True, capture_output=True, text=True)
        lines = res.stdout.strip().split('\n')
        revisions = []
        for line in lines:
            if not line:
                continue
            parts = line.split('|', 3)
            if len(parts) == 4:
                revisions.append({
                    "commit": parts[0],
                    "author": parts[1],
                    "date": parts[2],
                    "message": parts[3]
                })
        return revisions
    except Exception as e:
        logger.error(f"Error getting revisions for '{command_name}': {e}")
        return []

def git_rollback_command(command_name: str, commit_hash: str) -> bool:
    """Safe rollback that retrieves content from Git history and commits it as a new revision."""
    git_init_if_needed(command_name)
    commands_dir = os.path.join(BASE_DIR, 'src', 'commands', command_name)
    command_path = '__init__.py'
    full_path = os.path.join(commands_dir, command_path)
    
    # 1. Capture/commit any current uncommitted changes to the file first, to ensure no loss
    try:
        status_res = subprocess.run(["git", "status", "--porcelain", "--", command_path], cwd=commands_dir, check=True, capture_output=True, text=True)
        if status_res.stdout.strip():
            logger.info(f"Uncommitted changes found in '{command_path}' before rollback. Committing them first.")
            subprocess.run(["git", "add", command_path], cwd=commands_dir, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", f"Pre-rollback automatic state capture for {command_name}"], cwd=commands_dir, check=True, capture_output=True, env=git_env())
    except Exception as e:
        logger.warning(f"Failed to check or commit pre-rollback state: {e}")

    # 2. Read the code content at the target commit hash using git show
    try:
        git_show_cmd = ["git", "show", f"{commit_hash}:{command_path}"]
        res = subprocess.run(git_show_cmd, cwd=commands_dir, check=True, capture_output=True)
        code_bytes = res.stdout
    except subprocess.CalledProcessError as e:
        logger.error(f"Failed to retrieve code for '{command_name}' at commit {commit_hash}: {e.stderr.decode('utf-8', errors='replace')}")
        return False
    
    # 3. Write the retrieved content back to the file
    os.makedirs(os.path.dirname(full_path), exist_ok=True)
    with open(full_path, 'wb') as f:
        f.write(code_bytes)
        
    # 4. Stage and commit this rollback as a new commit
    try:
        subprocess.run(["git", "add", command_path], cwd=commands_dir, check=True, capture_output=True)
        commit_msg = f"Rollback command {command_name} to revision {commit_hash[:8]}"
        subprocess.run(["git", "commit", "-m", commit_msg], cwd=commands_dir, check=True, capture_output=True, env=git_env())
        logger.info(f"Successfully rolled back '{command_name}' to {commit_hash[:8]} and committed the rollback.")
    except Exception as e:
        logger.error(f"Failed to commit rollback of '{command_name}': {e}")
        
    # 5. Dynamic reloading
    try:
        from pyylmao.loader import load_commands
        from pyylmao.config import toggle_command
        load_commands(command_names=[command_name], force_reload=True)
        toggle_command(command_name, True, exception_if_missing=False)
    except Exception as e:
        logger.error(f"Failed to reload command '{command_name}' after rollback: {e}")
        
    return True

def pyylmao_init():
    global handlers, commands
    from pyylmao.command_repositories import enabled_commands, prepare_commands, write_status

    settings = load_config()
    enabled = enabled_commands(settings)
    failures = prepare_commands(BASE_DIR, settings)
    command_dir = BASE_DIR / "src" / "commands"
    block_unprepared_commands(
        name for name in failures if (command_dir / name / "__init__.py").is_file()
    )
    try:
        from pyylmao.chat_history import initialize_chat_history
        initialize_chat_history()
    except Exception:
        logger.error("Failed to initialize chat history storage", exc_info=True)
    handlers = load_handlers()
    commands = load_commands(
        command_names=[name for name in enabled if name not in failures],
        failures=failures,
    )
    loaded = [name for name in enabled if name in commands and name not in failures]
    for name in enabled:
        if name not in loaded:
            logger.warning("Command %s could not load: %s", name, failures.setdefault(name, "command source is missing"))
    try:
        write_status(BASE_DIR, loaded, failures)
    except OSError as error:
        logger.warning("Could not write command-status.json: %s", error)
    logger.info(f"Loaded {len(handlers)} handler(s) and {len(commands)} command(s).")
    try:
        from pyylmao.routing import install_output_routing
        install_output_routing()
    except Exception:
        logger.error("Failed to install output routing", exc_info=True)
    try:
        from pyylmao.scheduler import start_scheduler
        start_scheduler()
    except Exception:
        logger.error("Failed to start scheduler service", exc_info=True)
    if os.environ.get("PYYLMAO_WEB", "1") == "1":
        try:
            from pyylmao.web import start as start_web
            start_web()
        except Exception:
            logger.error("Failed to start web server", exc_info=True)
