"""Normalize irctokens lines into pybot's established command event interface."""

from dataclasses import dataclass, field
from pathlib import Path

from irctokens import Line, tokenise


class Hostmask(str):
    @property
    def nick(self):
        return self.split('!', 1)[0]

    @property
    def user(self):
        return self.partition('!')[2].partition('@')[0]

    @property
    def host(self):
        return self.partition('@')[2]


class EventType(str):
    def __new__(cls, name, code=None):
        value = super().__new__(cls, name)
        value.code = code or name
        return value


# Keep existing command subscriptions such as "namreply" and "whoisuser",
# while also exposing their numeric code to CommandModule.triggered_by().
NUMERIC_NAMES = {}
for _row in Path(__file__).with_name('irc_numerics.txt').read_text().splitlines():
    _parts = _row.partition('#')[0].split()
    if len(_parts) == 2:
        NUMERIC_NAMES[_parts[0]] = _parts[1]


@dataclass
class IRCEvent:
    type: EventType
    source: Hostmask = Hostmask('')
    target: str = ''
    arguments: list[str] = field(default_factory=list)
    tags: list[dict] = field(default_factory=list)
    raw_line: str = ''
    line: Line | None = None


def protocol_text(line: Line) -> str:
    wire = getattr(line, 'raw_line', None)
    if wire is not None:
        return wire.partition(' ')[2] if wire.startswith('@') else wire
    untagged = line.copy()
    untagged.tags = None
    return untagged.format()


def parse_events(line: Line | str, *, chantypes='#&') -> list[IRCEvent]:
    if isinstance(line, str):
        wire = line
        line = tokenise(wire)
        line.raw_line = wire
    command = line.command.upper()
    params = list(line.params)
    source = Hostmask(line.source or '')
    raw = protocol_text(line)
    tags = [{'key': key, 'value': value} for key, value in (line.tags or {}).items()]

    def event(name, target='', arguments=(), code=None):
        return IRCEvent(EventType(name, code), source, target, list(arguments), tags, raw, line)

    if command in ('PRIVMSG', 'NOTICE') and len(params) >= 2:
        target, text = params[:2]
        if text.startswith('\x01') and text.endswith('\x01'):
            body = text[1:-1]
            name = 'ctcp' if command == 'PRIVMSG' else 'ctcpreply'
            result = [event(name, target, [body])]
            if command == 'PRIVMSG' and body.startswith('ACTION '):
                result.append(event('action', target, [body[7:]]))
            return result
        public = bool(target and target[0] in chantypes)
        name = ('pubmsg' if public else 'privmsg') if command == 'PRIVMSG' else (
            'pubnotice' if public else 'privnotice')
        return [event(name, target, [text])]
    if command in ('JOIN', 'NICK', 'PING', 'PONG'):
        return [event(command.lower(), params[0] if params else '', params[1:])]
    if command == 'QUIT':
        return [event('quit', arguments=params)]
    if command == 'MODE':
        target = params[0] if params else ''
        name = 'mode' if target and target[0] in chantypes else 'umode'
        return [event(name, target, params[1:])]
    if command.isdigit():
        return [event(NUMERIC_NAMES.get(command, command),
                      params[0] if params else '', params[1:], code=command)]
    return [event(command.lower(), params[0] if params else '', params[1:])]
