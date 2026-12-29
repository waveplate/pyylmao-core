from __future__ import annotations
from abc import ABC, abstractmethod
from typing import Any, Optional, Callable, Dict, List
from dataclasses import dataclass, field

@dataclass
class MessageEvent:
    """A generic message event from any protocol."""
    text: str
    channel: str
    nickname: str
    username: str = ""
    hostname: str = ""
    source: str = ""  # Raw source string if available
    role: str = "user"
    raw_event: Any = None
    adapter: Optional[Adapter] = None
    event_type: str = "pubmsg"  # The parsed IRC event name (or another adapter's event type).
    target: str = ""  # The target nickname or channel if applicable
    msg_id: str = ""

    @property
    def raw_line(self) -> str:
        """Return the IRC protocol line without tags, reconstructing it if needed."""
        raw_line = getattr(self.raw_event, "raw_line", None)
        if raw_line is not None:
            return raw_line
        source_part = f":{self.source} " if self.source else ""
        type_part = {
            "pubmsg": "PRIVMSG", "privmsg": "PRIVMSG",
            "pubnotice": "NOTICE", "privnotice": "NOTICE", "notice": "NOTICE",
            "umode": "MODE",
        }.get(self.event_type, self.event_type.upper())
        
        # Determine standard target placement based on event type
        if self.event_type == "nick":
            target_part = f" {self.target}"
        elif self.event_type == "kick":
            target_part = f" {self.channel} {self.target}"
        else:
            target = self.target or self.channel
            target_part = f" {target}" if target else ""
            
        # For JOIN and NICK, the message/text is already represented, so no extra text part
        if self.event_type in ("join", "nick"):
            text_part = ""
        else:
            text_part = f" :{self.text}" if self.text else ""
            
        return f"{source_part}{type_part}{target_part}{text_part}"

    @property
    def is_pubmsg(self) -> bool:
        return self.event_type == "pubmsg"

    @property
    def is_privmsg(self) -> bool:
        return self.event_type == "privmsg"

    @property
    def is_notice(self) -> bool:
        return self.event_type in ("notice", "pubnotice", "privnotice")

    @property
    def is_pubnotice(self) -> bool:
        return self.event_type == "pubnotice"

    @property
    def is_privnotice(self) -> bool:
        return self.event_type == "privnotice"

    @property
    def is_join(self) -> bool:
        return self.event_type == "join"

    @property
    def is_part(self) -> bool:
        return self.event_type == "part"

    @property
    def is_quit(self) -> bool:
        return self.event_type == "quit"

    @property
    def is_nick(self) -> bool:
        return self.event_type == "nick"

    @property
    def is_kick(self) -> bool:
        return self.event_type == "kick"

    @property
    def is_ctcp(self) -> bool:
        return self.event_type == "ctcp"


class Adapter(ABC):
    """Base class for all protocol adapters (IRC, XMPP, Discord, etc.)."""
    
    def __init__(self, name: str):
        self.name = name

    @abstractmethod
    def start(self):
        """Start the adapter's connection loop (may be blocking)."""
        pass

    @abstractmethod
    def send_message(self, target: str, text: str):
        """Send a message to a target (user or channel)."""
        pass

    @abstractmethod
    def log_history(self, channel: str, nick: str, text: str, role: str = "user", **kwargs):
        """Log a message to the persistent history."""
        pass

    @abstractmethod
    def join_channel(self, channel: str):
        """Join a specific channel/room."""
        pass

    @abstractmethod
    def get_connection(self) -> Any:
        """Return the underlying connection object."""
        pass

    def get_channels(self) -> List[str]:
        """Return currently joined channels/rooms."""
        return []
