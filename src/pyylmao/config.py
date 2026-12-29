import os
import json
import logging
from pathlib import Path
from typing import Any, Dict, Optional, Literal, List, Tuple

logger = logging.getLogger(__name__)

try:
    BASE_DIR = Path(os.environ['PYYLMAO_HOME'])
except Exception as e:
    raise RuntimeError(f"Environment variable 'PYYLMAO_HOME' not set! Error: {repr(e)}")

try:
    VENV_DIR = Path(os.environ['PYYLMAO_VENV'])
except Exception as e:
    raise RuntimeError(f"Environment variable 'PYYLMAO_VENV' not set! Error: {repr(e)}")

CONFIG_PATH = BASE_DIR / 'config.json'

class Config:
    def __init__(self):
        self._data: Dict[str, Any] = {}
        self._loaded = False

    def load(self, path: Optional[Path] = None, force: bool = False) -> Dict[str, Any]:
        if self._loaded and not force:
            return self._data
        
        cfg_path = path or CONFIG_PATH
        try:
            with open(cfg_path, 'r', encoding='utf-8') as f:
                data = json.load(f) or {}
            if isinstance(data.get('enabled'), list):
                data['enabled'] = list(dict.fromkeys(data['enabled']))
            self._data = data
            logger.info(f"Loaded configuration from {cfg_path}")
        except Exception as e:
            logger.error(f"Failed to load config: {e}")
            if not self._data:
                self._data = {}
        
        self._loaded = True
        return self._data

    def save(self) -> bool:
        try:
            with open(CONFIG_PATH, 'w', encoding='utf-8') as f:
                json.dump(self._data, f, indent=4)
            return True
        except Exception as e:
            logger.error(f"Error saving configuration: {e}")
            return False

    def get(self, key: str, default: Any = None) -> Any:
        return self._data.get(key, default)

    def __getitem__(self, key: str) -> Any:
        return self._data[key]

    def __contains__(self, key: str) -> bool:
        return key in self._data

    def update(self, data: Dict[str, Any]):
        self._data.update(data)

# Global config instance
_config = Config()

def load_config(path: Optional[Path] = None, force: bool = False) -> Dict[str, Any]:
    return _config.load(path, force)

def get_config() -> Dict[str, Any]:
    return _config._data

def enabled_in_conf(command_name: str) -> bool:
    if 'enabled' not in _config:
        return False
    
    enabled = _config['enabled']
    if isinstance(enabled, list):
        return command_name in enabled
    elif isinstance(enabled, dict):
        return bool(enabled.get(command_name, False))
    return False

def toggle_command(command_name: str, enable: bool, exception_if_missing: bool = True) -> bool:
    if 'enabled' not in _config:
        _config.update({'enabled': []})
    
    enabled = _config['enabled']
    is_enabled = False
    if isinstance(enabled, list):
        is_enabled = command_name in enabled
    elif isinstance(enabled, dict):
        is_enabled = bool(enabled.get(command_name, False))

    if enable and is_enabled:
        if exception_if_missing:
            raise ValueError(f"Command '{command_name}' is already enabled.")
        return False
    if not enable and not is_enabled:
        if exception_if_missing:
            raise ValueError(f"Command '{command_name}' is not enabled.")
        return False

    if enable:
        if isinstance(enabled, list):
            if command_name not in enabled:
                enabled.append(command_name)
        else:
            enabled[command_name] = True
    else:
        if isinstance(enabled, list):
            _config._data['enabled'] = [c for c in enabled if c != command_name]
        else:
            enabled.pop(command_name, None)

    _config.save()
    return True
