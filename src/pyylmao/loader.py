import os
import re
import sys
import time
import hashlib
import inspect
import types
import threading
import importlib
import importlib.util
import logging
from enum import Enum
from pathlib import Path
from typing import Optional, List, Dict, Callable, Any

_load_lock = threading.RLock()

try:
    import llm
except ImportError:
    llm = None
from pyylmao.config import BASE_DIR, get_config, enabled_in_conf, toggle_command as _toggle_command

logger = logging.getLogger(__name__)

# Ensure pyylmao.commands namespace package is registered dynamically
if 'pyylmao.commands' not in sys.modules:
    cmd_pkg = types.ModuleType('pyylmao.commands')
    cmd_pkg.__path__ = [str(BASE_DIR / 'src' / 'commands')]
    sys.modules['pyylmao.commands'] = cmd_pkg

def _get_dir_max_mtime(dir_path: str) -> float:
    max_mtime = 0.0
    try:
        for root, _, files in os.walk(dir_path):
            for file in files:
                if file.endswith('.py'):
                    max_mtime = max(max_mtime, os.path.getmtime(os.path.join(root, file)))
    except Exception:
        pass
    return max_mtime

class ModuleType(Enum):
    ENTRYPOINT = 1
    HANDLER = 2
    TOOLBOX = 3

class MessageEvent:
    def __init__(self, text: str, channel: str, nickname: str, username: str, hostname: str, event_type: str = 'pubmsg', target: str = '', raw_line: str = '', msg_id: str = ''):
        self.text = text
        self.channel = channel
        self.nickname = nickname
        self.username = username
        self.hostname = hostname
        self.event_type = event_type
        self.target = target
        self.raw_line = raw_line
        self.msg_id = msg_id

class CommandModule:
    name: str
    path: str
    mtime: float
    type: ModuleType
    module: types.ModuleType
    pattern: re.Pattern
    entry_fn: Optional[Callable]
    triggers: set
    match_field: str

    def __init__(self, name: str, module: types.ModuleType, path: str, mtime: float):
        self.name = name
        self.path = path
        self.mtime = mtime
        self.module = module
        self.entry_fn = None
        self._set_module_type_and_entry_fn()
        self._set_pattern()
        self.triggers = {'pubmsg'}
        self.match_field = 'text'
        self._set_trigger_and_match_field()

    def _get_toolbox(self):
        if llm is None or not hasattr(llm, 'Toolbox'):
            return None
        for attr_name in dir(self.module):
            attr = getattr(self.module, attr_name)
            if inspect.isclass(attr):
                try:
                    if issubclass(attr, llm.Toolbox):
                        return attr
                except TypeError:
                    pass
        return None

    def _set_pattern(self):
        pattern_attr = None
        if self.type == ModuleType.ENTRYPOINT:
            pattern_attr = getattr(self.module, 'pattern', None)
        elif self.type == ModuleType.TOOLBOX:
            toolbox = self._get_toolbox()
            if toolbox:
                pattern_attr = getattr(toolbox, 'pattern', None)
        elif self.type == ModuleType.HANDLER:
            metadata = getattr(self.module, 'metadata', None)
            if metadata:
                pattern_attr = metadata.get('pattern')
        
        if pattern_attr is None:
            self.pattern = None
        else:
            self.pattern = re.compile(pattern_attr)

    def _set_trigger_and_match_field(self):
        raw_trigger = 'pubmsg'
        if self.type == ModuleType.ENTRYPOINT:
            raw_trigger = getattr(self.module, 'trigger_on', 'pubmsg')
            self.match_field = getattr(self.module, 'match_field', 'text')
        elif self.type == ModuleType.TOOLBOX:
            toolbox = self._get_toolbox()
            if toolbox:
                raw_trigger = getattr(toolbox, 'trigger_on', 'pubmsg')
                self.match_field = getattr(toolbox, 'match_field', 'text')
        elif self.type == ModuleType.HANDLER:
            metadata = getattr(self.module, 'metadata', None)
            if metadata:
                raw_trigger = metadata.get('trigger_on', 'pubmsg')
                self.match_field = metadata.get('match_field', 'text')
        
        if isinstance(raw_trigger, str):
            self.triggers = {raw_trigger.lower()}
        else:
            self.triggers = {t.lower() for t in raw_trigger}
        if 'notice' in self.triggers:
            self.triggers.update(('pubnotice', 'privnotice'))

    def _set_module_type_and_entry_fn(self):
        if hasattr(self.module, 'entrypoint') and callable(getattr(self.module, 'entrypoint')):
            self.type = ModuleType.ENTRYPOINT
            self.entry_fn = getattr(self.module, 'entrypoint')
            return
        if hasattr(self.module, 'handle') and callable(getattr(self.module, 'handle')):
            self.type = ModuleType.HANDLER
            self.entry_fn = getattr(self.module, 'handle')
            return
        _toolbox = self._get_toolbox()
        if _toolbox:
            self.type = ModuleType.TOOLBOX
            self.entry_fn = getattr(_toolbox, '__entrypoint__', None)
            return
        logger.warning(f"Module '{self.name}' does not appear to be a valid command module")
        raise ValueError(f"Module '{self.name}' does not appear to be a valid command module")

    def triggered_by(self, event: str | MessageEvent) -> bool:
        if not self.is_user_triggerable:
            return False
        if isinstance(event, str):
            if 'pubmsg' not in self.triggers and '*' not in self.triggers:
                return False
            return bool(self.pattern.search(event))
        
        event_type = getattr(event, 'event_type', 'pubmsg').lower()
        if event_type == 'all_raw_messages' and event_type not in self.triggers:
            return False
        raw_type = getattr(getattr(event, 'raw_event', None), 'type', None)
        event_code = getattr(raw_type, 'code', event_type)
        if not self.triggers.intersection((event_type, event_code, '*')):
            return False
        
        match_val = getattr(event, self.match_field, None)
        if match_val is None:
            return False
        return bool(self.pattern.search(str(match_val)))

    @property
    def is_user_triggerable(self) -> bool:
        """Whether this module can be invoked by matching an incoming event."""
        if self.pattern is None:
            return False
        if self.type == ModuleType.TOOLBOX:
            toolbox = self._get_toolbox()
            return bool(toolbox and callable(getattr(toolbox, "_onload", None)))
        return callable(self.entry_fn)

class CommandContext:
    def __init__(self, event: MessageEvent, module: CommandModule, args: Optional[List[str]] = None):
        self.event = event
        self.module = module
        if args is not None:
            self.args = args
            return
        if not module.triggered_by(event):
            raise ValueError('Module pattern does not match the given message')
        self.args = self.capture_args() or []

    @property
    def name(self) -> str:
        return self.module.name

    @property
    def type(self) -> ModuleType:
        return self.module.type

    @property
    def channel(self) -> str:
        return self.event.channel

    @property
    def nickname(self) -> str:
        return self.event.nickname

    @property
    def username(self) -> str:
        return self.event.username

    @property
    def hostname(self) -> str:
        return self.event.hostname

    @property
    def text(self) -> str:
        return self.event.text

    @property
    def pattern(self) -> re.Pattern:
        return self.module.pattern

    @property
    def filepath(self) -> str:
        return self.module.path

    @property
    def entrypoint(self) -> Callable:
        return self.module.entry_fn

    @property
    def event_type(self) -> str:
        return getattr(self.event, 'event_type', 'pubmsg')

    @property
    def target(self) -> str:
        return getattr(self.event, 'target', '')

    @property
    def raw_line(self) -> str:
        return getattr(self.event, 'raw_line', '')

    def capture_args(self) -> List[str] | None:
        if self.module.pattern is None:
            return None
        match_val = getattr(self.event, self.module.match_field, '')
        m = self.module.pattern.search(str(match_val))
        if not m:
            return None
        return list(m.groups())

    @property
    def entrypoint_kwargs(self) -> Dict[str, Any]:
        return {
            'args': self.args,
            'channel': self.channel,
            'nickname': self.nickname,
            'username': self.username,
            'hostname': self.hostname,
        }

    def __str__(self) -> str:
        return f"<CommandContext name={self.name} channel={self.channel} nickname={self.nickname} message={self.text}>"

def _get_package_path(package_name: str) -> Optional[Path]:
    package = sys.modules.get(package_name)
    if package and hasattr(package, '__file__') and package.__file__:
        return Path(package.__file__).parent
    return None

commands: Dict[str, CommandModule] = {}
handlers: Dict[str, CommandModule] = {}
_unprepared_commands: set[str] = set()


def block_unprepared_commands(names) -> None:
    with _load_lock:
        _unprepared_commands.clear()
        _unprepared_commands.update(names)
        for name in _unprepared_commands:
            commands.pop(name, None)

def command_loaded(name: str) -> bool:
    return name in commands

def _unload_command_module(name: str) -> None:
    with _load_lock:
        commands.pop(name, None)
        module_name = f"pyylmao.commands.{name}"
        prefix = f"pyylmao.commands.{name}."
        for mod_name in list(sys.modules.keys()):
            if mod_name.startswith(prefix):
                del sys.modules[mod_name]
        if module_name in sys.modules:
            del sys.modules[module_name]
        parent_pkg = sys.modules.get('pyylmao.commands')
        if parent_pkg is not None and hasattr(parent_pkg, name):
            delattr(parent_pkg, name)


def toggle_command(name: str, enabled: bool, exception_if_missing: bool = True) -> bool:
    try:
        state_str = 'enable' if enabled else 'disable'
        success = _toggle_command(name, enabled, exception_if_missing=exception_if_missing)
        if not success:
            logger.warning(f"Failed to {state_str} command '{name}', likely already {state_str}d")
            return False

        if enabled:
            from pyylmao.command_repositories import prepare_commands

            cfg = get_config()
            failures = prepare_commands(
                BASE_DIR,
                {
                    "enabled": [name],
                    "command_repositories": cfg.get("command_repositories", []),
                },
            )
            if name in failures:
                _toggle_command(name, False, exception_if_missing=False)
                raise ValueError(f"Command '{name}' could not load: {failures[name]}")

            with _load_lock:
                _unprepared_commands.discard(name)

            commands_root = Path(BASE_DIR) / "src" / "commands"
            _seed_command_and_sibling_kv_defaults(name, commands_root, force=True)

            load_failures: Dict[str, str] = {}
            load_commands(command_names=[name], force_reload=True, failures=load_failures)
            if name in load_failures:
                _toggle_command(name, False, exception_if_missing=False)
                raise RuntimeError(f"Command '{name}' failed to load: {load_failures[name]}")
        else:
            _unload_command_module(name)

        logger.info(f"Command '{name}' successfully {state_str}d.")
        return True
    except Exception as e:
        logger.error(f"Error toggling command {name}: {e}")
        raise

def _load_command_module(name: str, filepath: str, mtime: float) -> CommandModule:
    with _load_lock:
        module_name = f"pyylmao.commands.{name}"
        
        # Purge cached submodules to force a clean import
        prefix = f"pyylmao.commands.{name}."
        for mod_name in list(sys.modules.keys()):
            if mod_name.startswith(prefix):
                del sys.modules[mod_name]
                
        if module_name in sys.modules:
            del sys.modules[module_name]

        try:
            spec = importlib.util.spec_from_file_location(module_name, filepath)
            if spec is None or spec.loader is None:
                raise ImportError(f"spec not found for {filepath}")
            module = importlib.util.module_from_spec(spec)
            sys.modules[module_name] = module

            parent_pkg = sys.modules.get('pyylmao.commands')
            if parent_pkg is not None:
                setattr(parent_pkg, name, module)

            spec.loader.exec_module(module)
            return CommandModule(name=name, module=module, path=filepath, mtime=mtime)
        except Exception as e:
            logger.error(f"Failed to load module {name} from {filepath}: {e}", exc_info=True)
            if module_name in sys.modules:
                del sys.modules[module_name]
            parent_pkg = sys.modules.get('pyylmao.commands')
            if parent_pkg is not None and hasattr(parent_pkg, name):
                delattr(parent_pkg, name)
            raise

_last_reload_check = 0.0

def commands_needing_reload(enabled_only: bool = True) -> list[str]:
    with _load_lock:
        global _last_reload_check
        now = time.time()
        if now - _last_reload_check < 3.0:
            return []
        _last_reload_check = now
        stale = []
        try:
            cfg = get_config()
            raw_names = cfg.get('enabled', []) if enabled_only else None
            names_to_check = list(dict.fromkeys(raw_names)) if raw_names is not None else None
            mod_paths = None
            
            if not enabled_only:
                mod_paths = _get_module_entry_paths(enabled_only=False)
                names_to_check = list(mod_paths.keys())

            for name in names_to_check:
                module = commands.get(name)
                if not module:
                    if mod_paths is None:
                        mod_paths = _get_module_entry_paths(enabled_only=enabled_only)
                    if name in mod_paths:
                        stale.append(name)
                else:
                    try:
                        mtime = _get_dir_max_mtime(os.path.dirname(module.path))
                        if module.mtime != mtime:
                            stale.append(name)
                    except (FileNotFoundError, OSError):
                        commands.pop(name, None)
                        module_name = f"pyylmao.commands.{name}"
                        if module_name in sys.modules:
                            del sys.modules[module_name]
                        parent_pkg = sys.modules.get('pyylmao.commands')
                        if parent_pkg is not None and hasattr(parent_pkg, name):
                            delattr(parent_pkg, name)
                        logger.info(f"Command '{name}' at {module.path} was deleted. Removed from loaded commands.")
        except Exception:
            logger.error('Error checking for changed commands', exc_info=True)
        return stale

def _get_module_entry_paths(enabled_only: bool = True) -> Dict[str, str]:
    cd = os.path.join(BASE_DIR, 'src', 'commands')
    if not os.path.isdir(cd):
        return {}
    command_dirs = {}
    for module_name in os.listdir(cd):
        if module_name in _unprepared_commands:
            continue
        if enabled_only and not enabled_in_conf(module_name):
            continue
        if module_name.startswith('.'):
            continue
        init_py = os.path.join(cd, module_name, '__init__.py')
        if not os.path.isfile(init_py):
            continue
        command_dirs[module_name] = init_py
    return command_dirs


def _merge_missing_defaults(current: dict, defaults: dict) -> int:
    """Add missing values from defaults without overwriting user state."""
    added = 0
    for key, default_value in defaults.items():
        if key not in current:
            current[key] = default_value
            added += 1
        elif isinstance(current[key], dict) and isinstance(default_value, dict):
            added += _merge_missing_defaults(current[key], default_value)
    return added


def _find_kv_initial_path(cmd_dir: str) -> Optional[str]:
    for filename in ("_kv_initial.json", "kv_initial.json"):
        candidate = os.path.join(cmd_dir, filename)
        if os.path.isfile(candidate):
            return candidate
    return None


def _seed_command_kv_defaults(module_name: str, cmd_dir: str, *, force: bool = False) -> int:
    """Apply a command's versioned initializer without overwriting live state."""
    defaults_path = _find_kv_initial_path(cmd_dir)
    if not defaults_path:
        return 0

    import json
    from pyylmao.kv import KvContext

    with open(defaults_path, "rb") as defaults_file:
        raw_defaults = defaults_file.read()
    defaults = json.loads(raw_defaults.decode("utf-8"))
    if not isinstance(defaults, dict):
        raise ValueError(f"{defaults_path} must contain a JSON object")

    initializer_hash = hashlib.sha256(raw_defaults).hexdigest()
    metadata = KvContext("pyylmao.kv.initializers")
    if not force and metadata.get([module_name], default="").expect(str) == initializer_hash:
        return 0

    kv = KvContext(f"commands.{module_name}")
    current = kv.get(".", default={}).expect(dict)
    added = _merge_missing_defaults(current, defaults)
    if added:
        kv.set(".", current).expect()
        logger.info(
            "Initialized %d default KV value(s) for commands.%s from %s",
            added,
            module_name,
            os.path.basename(defaults_path),
        )
    metadata.set([module_name], initializer_hash).expect()
    return added


def _seed_command_and_sibling_kv_defaults(
    module_name: str,
    commands_root: Path,
    *,
    force: bool = False,
    _visited: Optional[set] = None,
) -> int:
    """Seed KV defaults for a command and any sibling commands in _command_dependencies.json."""
    visited = _visited if _visited is not None else set()
    if module_name in visited:
        return 0
    visited.add(module_name)

    cmd_dir = commands_root / module_name
    if not cmd_dir.is_dir():
        return 0

    added = 0
    manifest = cmd_dir / "_command_dependencies.json"
    if manifest.is_file():
        import json

        try:
            deps = json.loads(manifest.read_text(encoding="utf-8"))
        except Exception:
            deps = []
        if isinstance(deps, list):
            for dep in deps:
                if isinstance(dep, str) and dep:
                    added += _seed_command_and_sibling_kv_defaults(
                        dep, commands_root, force=force, _visited=visited
                    )

    added += _seed_command_kv_defaults(module_name, str(cmd_dir), force=force)
    return added

def load_commands(
    command_names: Optional[List[str]] = None,
    enabled_only: bool = True,
    force_reload: bool = False,
    *,
    failures: Optional[Dict[str, str]] = None,
) -> Dict[str, CommandModule]:
    with _load_lock:
        cd = BASE_DIR / 'src' / 'commands'
        if not os.path.isdir(cd):
            global commands
            commands = {}
            return commands
        
        mod_paths = _get_module_entry_paths(enabled_only=enabled_only)
        if isinstance(command_names, list):
            mod_paths = {k: v for k, v in mod_paths.items() if k in command_names}
        
        present = set()
        for module_name, init_py in mod_paths.items():
            present.add(module_name)
            mtime = _get_dir_max_mtime(os.path.dirname(init_py))
            pyymodule = commands.get(module_name)
            
            if not force_reload and pyymodule is not None and pyymodule.mtime == mtime:
                continue
            
            try:
                _seed_command_and_sibling_kv_defaults(module_name, Path(cd))
                commands[module_name] = _load_command_module(module_name, init_py, mtime)
                logger.info(f"Loaded command '{module_name}'")
            except Exception as e:
                if failures is not None:
                    failures[module_name] = f"{type(e).__name__}: {e}"
                logger.warning(f"Skipping command {module_name}: {repr(e)}")
                    
        if command_names is None:
            cfg = get_config()
            for name in list(commands.keys()):
                if enabled_only:
                    if name in cfg.get('enabled', []) and name not in present:
                        del commands[name]
                else:
                    if name not in present:
                        del commands[name]
                
        return commands

def load_handlers() -> Dict[str, CommandModule]:
    top_level_pkg = __package__.split('.')[0] if __package__ else 'pyylmao'
    base_dir = _get_package_path(top_level_pkg)
    if not base_dir:
        raise ModuleNotFoundError(f"Could not find package path for '{top_level_pkg}'")
    handlers_dir = base_dir / 'handlers'
    if not handlers_dir.is_dir():
        return {}
    
    for handler_file in handlers_dir.iterdir():
        if not (handler_file.is_file() and handler_file.name.endswith('.py') and not handler_file.name.startswith('_')):
            continue
        module_name = handler_file.stem
        full_module_name = f"{top_level_pkg}.handlers.{module_name}"
        try:
            if full_module_name in sys.modules:
                module = importlib.reload(sys.modules[full_module_name])
            else:
                module = importlib.import_module(full_module_name)
            handlers[module_name] = CommandModule(
                name=module_name,
                module=module,
                path=str(handler_file),
                mtime=handler_file.stat().st_mtime
            )
        except Exception as e:
            logger.error(f"Failed to import handler {full_module_name}: {e}")
            
    return handlers

def reload_handlers(names: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    results = []
    targets = []
    if isinstance(names, list):
        for n in names:
            targets.extend([k for k in sys.modules.keys() if n in k])
    
    targets = sorted(list(set(targets)))
    
    for modname in targets:
        item = {'name': modname, 'exception': False}
        try:
            importlib.reload(sys.modules[modname])
        except Exception as e:
            item['exception'] = str(e)
        results.append(item)
        
    load_handlers()
    return results

def reload_modules(names: List[str]) -> List[Dict[str, Any]]:
    results = []
    for name in names:
        matches = [m for m in sys.modules if name in m]
        for modname in matches:
            res = {'name': modname, 'exception': False}
            try:
                importlib.reload(sys.modules[modname])
            except Exception as e:
                res['exception'] = str(e)
            results.append(res)
    return results
