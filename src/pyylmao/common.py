from __future__ import annotations

import re
import sys
import ast
import llm
import types
import enum
import inspect
import logging

from pathlib import Path
from typing import Optional, Any, Callable, Dict, List

# from pyylmao.loader import commands, handlers
from pyylmao.config import BASE_DIR, get_config, enabled_in_conf, load_config, toggle_command as _toggle_command

logger = logging.getLogger(__name__)


def extract_pattern_from_file(filepath: Path) -> Optional[str]:
    """
    Attempts to extract the pattern attribute from the main class in a module file using AST,
    with a regex search fallback.
    """
    content = ""
    # Try AST parsing first to safely inspect the code structure without execution side-effects
    try:
        with open(filepath, 'r', encoding='utf-8') as f:
            content = f.read()
        
        tree = ast.parse(content, filename=str(filepath))
        
        # Look for a ClassDef that assigns to 'pattern' in its body
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                for stmt in node.body:
                    if isinstance(stmt, ast.Assign):
                        for target in stmt.targets:
                            if isinstance(target, ast.Name) and target.id == 'pattern':
                                if isinstance(stmt.value, (ast.Constant, ast.Str)):
                                    if hasattr(stmt.value, 'value'):
                                        return stmt.value.value
                                    elif hasattr(stmt.value, 's'):
                                        return stmt.value.s
        
        # Fallback: check for a module-level pattern assignment
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == 'pattern':
                        if isinstance(node.value, (ast.Constant, ast.Str)):
                            if hasattr(node.value, 'value'):
                                return node.value.value
                            elif hasattr(node.value, 's'):
                                return node.value.s
    except Exception as e:
        logger.debug(f"AST parsing failed for {filepath}: {e}")

    # Fallback to regex matching on file content (useful if file has syntax errors or complex structures)
    if content:
        try:
            pattern_regex = re.compile(
                r'pattern\s*=\s*r[\'"]{3}(.*?)[\'"]{3}|pattern\s*=\s*r[\'"](.*?)[\'"]',
                re.DOTALL
            )
            pattern_match = pattern_regex.search(content)
            if pattern_match:
                return pattern_match.group(1) or pattern_match.group(2)
        except Exception as e:
            logger.debug(f"Regex matching failed for {filepath}: {e}")
            
    return None


def get_commands_info() -> Dict[str, Dict[str, Any]]:
    """
    Attempts to get the following information for every command module in ./src/commands/:
    - name (the directory name)
    - pattern (the pattern attribute of the class)
    - enabled (whether it is enabled in the configuration)

    Returns:
        Dict[str, Dict[str, Any]]: A dictionary mapping each module's name to its details:
            {
                "module_name": {
                    "name": "module_name",
                    "pattern": "pattern_string_or_none",
                    "enabled": bool
                }
            }
    """
    # Ensure config is loaded
    try:
        load_config()
    except Exception as e:
        logger.error(f"Error loading configuration: {e}")

    commands_dir = BASE_DIR / 'src' / 'commands'
    if not commands_dir.is_dir():
        # Fallback if BASE_DIR is relative or environment not set
        commands_dir = Path('./src/commands')

    info = {}
    if not commands_dir.is_dir():
        logger.warning(f"Commands directory not found at {commands_dir}")
        return info

    for entry in commands_dir.iterdir():
        if not entry.is_dir():
            continue
        if entry.name.startswith('.'):
            continue
        
        init_py = entry / '__init__.py'
        if not init_py.is_file():
            continue

        name = entry.name
        enabled = False
        try:
            enabled = enabled_in_conf(name)
        except Exception as e:
            logger.error(f"Error checking enabled status for command '{name}': {e}")

        pattern = extract_pattern_from_file(init_py)

        info[name] = {
            "name": name,
            "pattern": pattern,
            "enabled": enabled
        }

    return info


