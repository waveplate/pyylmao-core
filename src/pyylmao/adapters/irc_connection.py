"""Thread-safe command API backed exclusively by ircrobots and irctokens."""

import asyncio
import logging
import os

from irctokens import Line, build, tokenise

logger = logging.getLogger(__name__)


class _ChatLine(Line):
    def format(self):
        wire = super().format()
        text = self.params[-1]
        if text and ' ' not in text and not text.startswith(':'):
            # Use the trailing parameter even for a single-word message.
            return wire[:-len(text)] + ':' + text
        return wire


def split_message(text, limit):
    """Keep whitespace and IRC formatting intact while respecting byte limits."""
    if limit < 4:
        raise ValueError('IRC target leaves no room for message text')
    for line in str(text).replace('\r', '').split('\n'):
        data = line.encode('utf8', errors='replace')
        if not data:
            yield ' '
        while data:
            end = min(limit, len(data))
            while end and end < len(data) and data[end] & 0xC0 == 0x80:
                end -= 1
            yield data[:end].decode('utf8')
            data = data[end:]


class IRCConnection:
    """Use synchronous sends in command threads and async queries in any loop.

    No socket or asyncio queue is accessed from a command worker. Every
    operation is scheduled onto the bot's connection loop, including after a
    reconnect replaces the native Server object.
    """

    def __init__(self, owner, name):
        self.owner = owner
        self.name = name
        try:
            self.max_line_bytes = int(os.environ.get('IRC_MAX_LINE_BYTES', '512'))
            if self.max_line_bytes <= 0:
                raise ValueError
        except ValueError:
            logger.warning('Invalid IRC_MAX_LINE_BYTES; using default 512 bytes')
            self.max_line_bytes = 512

    @property
    def server(self):
        return self.owner.servers.get(self.name)

    @property
    def socket(self):
        writer = getattr(self.server, '_writer', None)
        stream = getattr(writer, '_writer', None)
        return stream.get_extra_info('socket') if stream is not None else None

    def is_connected(self):
        server = self.server
        return bool(server is not None and server.registered and not server.disconnected
                    and getattr(server, '_writer', None) is not None)

    def get_nickname(self):
        return getattr(self.server, 'nickname', None) or self.owner.config['nickname']

    def _on_loop(self):
        try:
            return asyncio.get_running_loop() is self.owner.loop
        except RuntimeError:
            return False

    def _schedule(self, coroutine):
        if not self.owner.loop.is_running():
            coroutine.close()
            raise ConnectionError('IRC connection loop is not running')
        if self._on_loop():
            future = self.owner.loop.create_task(coroutine)
        else:
            future = asyncio.run_coroutine_threadsafe(coroutine, self.owner.loop)

        def report(done):
            if not done.cancelled():
                error = done.exception()
                if error is not None:
                    logger.error('IRC operation failed: %s', error)

        future.add_done_callback(report)
        return future

    def send_raw(self, raw):
        if '\n' in raw or '\r' in raw:
            raise ValueError('send_raw accepts one IRC protocol line')
        line = tokenise(raw)
        return self._send(line)

    def _send(self, line):
        if not self.is_connected():
            raise ConnectionError('IRC is not registered')
        if line.command in ('PRIVMSG', 'NOTICE') and len(line.params) == 2:
            line = _ChatLine(line.tags, line.source, line.command, line.params)
        wire = line.format()
        if '\r' in wire or '\n' in wire:
            raise ValueError('IRC parameters cannot contain newlines')
        if len(wire.encode('utf8')) + 2 > self.max_line_bytes:
            raise ValueError(f'IRC line exceeds {self.max_line_bytes} bytes including CRLF')

        async def send():
            server = self.server
            if not self.is_connected():
                raise ConnectionError('IRC disconnected before sending')
            if line.command == 'NICK':
                # Native nickname recovery must follow an explicit user
                # change rather than immediately reclaim the previous nick.
                server.params.nickname = line.params[0]
            return await server.send(line)

        return self._schedule(send())

    def send_items(self, command, *params):
        return self._send(build(str(command).upper(), [str(p) for p in params if p != '']))

    def privmsg(self, target, text):
        result = None
        limit = self.max_line_bytes - 2 - len(f'PRIVMSG {target} :'.encode('utf8'))
        for part in split_message(text, limit):
            result = self._send(build('PRIVMSG', [target, part]))
        return result

    def notice(self, target, text):
        result = None
        limit = self.max_line_bytes - 2 - len(f'NOTICE {target} :'.encode('utf8'))
        for part in split_message(text, limit):
            result = self._send(build('NOTICE', [target, part]))
        return result

    def join(self, channel, key=''):
        return self.send_items('JOIN', channel, key)

    def part(self, channel, message=''):
        return self.send_items('PART', channel, message)

    def nick(self, nickname):
        return self.send_items('NICK', nickname)

    def kick(self, channel, nickname, comment=''):
        return self.send_items('KICK', channel, nickname, comment)

    def invite(self, nickname, channel):
        return self.send_items('INVITE', nickname, channel)

    def mode(self, target, *modes):
        return self.send_items('MODE', target, *' '.join(map(str, modes)).split())

    def topic(self, channel, topic=None):
        return self._send(build('TOPIC', [channel] + ([] if topic is None else [topic])))

    def names(self, channels=()):
        return self.send_items('NAMES', channels if isinstance(channels, str) else ','.join(channels))

    def who(self, target=''):
        return self.send_items('WHO', target)

    def ctcp(self, target, command, text=''):
        return self.privmsg(target, '\x01' + command + (' ' + text if text else '') + '\x01')

    def ctcp_reply(self, target, text):
        return self.notice(target, '\x01' + text + '\x01')

    def pong(self, text):
        return self.send_items('PONG', text)

    def quit(self, message='Leaving'):
        return self.send_items('QUIT', message)

    def disconnect(self, message='Leaving'):
        return self.owner.stop()

    async def whois_async(self, nickname, *, timeout=20):
        async def query():
            if not self.is_connected():
                raise ConnectionError('IRC is not registered')
            return await self.server.send_whois(nickname, timeout=timeout)

        if self._on_loop():
            return await query()
        if not self.owner.loop.is_running():
            raise ConnectionError('IRC connection loop is not running')
        future = asyncio.run_coroutine_threadsafe(query(), self.owner.loop)
        return await asyncio.wrap_future(future)

    def whois(self, nickname, *, timeout=20):
        """Return a Whois object (or None) to a synchronous command worker."""
        if self._on_loop():
            raise RuntimeError('Use await connection.whois_async() on the IRC loop')
        if not self.owner.loop.is_running():
            raise ConnectionError('IRC connection loop is not running')
        future = asyncio.run_coroutine_threadsafe(
            self.whois_async(nickname, timeout=timeout), self.owner.loop)
        try:
            return future.result(timeout=timeout + 1)
        except BaseException:
            future.cancel()
            raise
