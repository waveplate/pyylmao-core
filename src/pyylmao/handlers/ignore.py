"""Persistent hostmask ignores managed by the bot owner."""

from __future__ import annotations

import logging
import re
import threading
from typing import Pattern

from pyylmao.acl import Role, acl_manager
from pyylmao.kv.backends.sqlite import KvContext

logger = logging.getLogger(__name__)

metadata = {
    "pattern": r"^([!?])(ignore|unignore|ignores)(?:\s+(.+))?$",
    "description": "Ignore users whose full IRC hostmask matches a regular expression",
    "usage": "!ignore <regexp> | !unignore <regexp> | !ignores",
}

_store = KvContext("pyylmao.ignore")
_patterns_lock = threading.RLock()
_pattern_strings: tuple[str, ...] | None = None
_compiled_patterns: tuple[Pattern[str], ...] = ()


def _compile_patterns(patterns: list[str]) -> tuple[Pattern[str], ...]:
    compiled = []
    for pattern in patterns:
        try:
            compiled.append(re.compile(pattern))
        except re.error as exc:
            logger.warning("Skipping invalid stored hostmask ignore %r: %s", pattern, exc)
    return tuple(compiled)


def _load_patterns() -> tuple[str, ...]:
    global _pattern_strings, _compiled_patterns

    with _patterns_lock:
        if _pattern_strings is not None:
            return _pattern_strings

        try:
            stored = _store.get("hostmasks", default=[]).expect(list)
            patterns = [value for value in stored if isinstance(value, str)]
        except Exception:
            logger.error("Failed to load hostmask ignores", exc_info=True)
            patterns = []

        _pattern_strings = tuple(patterns)
        _compiled_patterns = _compile_patterns(patterns)
        return _pattern_strings


def list_patterns() -> tuple[str, ...]:
    """Return the configured hostmask regular expressions."""
    return _load_patterns()


def add_pattern(pattern: str) -> bool:
    """Persist a validated pattern; return False when it already exists."""
    global _pattern_strings, _compiled_patterns

    re.compile(pattern)
    with _patterns_lock:
        patterns = list(_load_patterns())
        if pattern in patterns:
            return False
        patterns.append(pattern)
        _store.set("hostmasks", patterns).expect()
        _pattern_strings = tuple(patterns)
        _compiled_patterns = _compile_patterns(patterns)
        return True


def remove_pattern(pattern: str) -> bool:
    """Remove an exact pattern; return False when it is not configured."""
    global _pattern_strings, _compiled_patterns

    with _patterns_lock:
        patterns = list(_load_patterns())
        if pattern not in patterns:
            return False
        patterns.remove(pattern)
        _store.set("hostmasks", patterns).expect()
        _pattern_strings = tuple(patterns)
        _compiled_patterns = _compile_patterns(patterns)
        return True


def build_hostmask(nickname: str, username: str, hostname: str) -> str:
    """Build the complete IRC hostmask exactly as observed on the event."""
    return f"{nickname}!{username}@{hostname}"


def is_ignored(nickname: str, username: str, hostname: str) -> bool:
    """Return whether an IRC identity is ignored, except for ACL owners."""
    if not (nickname and username and hostname):
        return False

    user = acl_manager.authenticate_irc(nickname, username, hostname)
    if user.role == Role.OWNER:
        return False

    hostmask = build_hostmask(nickname, username, hostname)
    _load_patterns()
    with _patterns_lock:
        return any(pattern.search(hostmask) for pattern in _compiled_patterns)


def _help_message() -> str:
    return (
        "Hostmask ignore usage:\n"
        "  !ignore <regexp> - ignore matching nick!user@host values\n"
        "  !unignore <regexp> - remove an exact regexp\n"
        "  !ignores - list configured regexps"
    )


async def handle(args, connection, channel, nickname, username, hostname):
    prefix = args[0]
    command = args[1].lower()
    pattern = args[2] if len(args) > 2 else None

    user = acl_manager.authenticate_irc(nickname, username, hostname)
    if user.role != Role.OWNER:
        return "Only acl.OWNER may manage hostmask ignores."

    if prefix == "?":
        return _help_message()

    if command == "ignores" or (command == "ignore" and not pattern):
        patterns = list_patterns()
        if not patterns:
            return "No hostmask ignore regexps configured."
        return "Hostmask ignore regexps:\n" + "\n".join(
            f"  {index}. {value}" for index, value in enumerate(patterns, start=1)
        )

    if not pattern:
        return _help_message()

    if command == "ignore":
        try:
            added = add_pattern(pattern)
        except re.error as exc:
            return f"Invalid hostmask regexp: {exc}"
        except Exception:
            logger.error("Failed to add hostmask ignore", exc_info=True)
            return "Failed to save hostmask ignore regexp."
        if not added:
            return f"Hostmask ignore regexp already exists: {pattern}"
        return f"Ignoring hostmasks matching: {pattern}"

    try:
        removed = remove_pattern(pattern)
    except Exception:
        logger.error("Failed to remove hostmask ignore", exc_info=True)
        return "Failed to remove hostmask ignore regexp."
    if not removed:
        return f"Hostmask ignore regexp not found: {pattern}"
    return f"Removed hostmask ignore regexp: {pattern}"
