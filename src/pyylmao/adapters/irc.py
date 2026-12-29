from __future__ import annotations
import asyncio
import logging
import socket
import threading
import time
import uuid
from typing import Any, Optional, List

from ircrobots import Bot, ConnectionParams, SASLUserPass, Server
from ircrobots.interface import SendPriority
from ircrobots.security import TLSNoVerify, TLSVerifyChain

from pyylmao.adapters.base import Adapter, MessageEvent
from pyylmao.adapters.irc_connection import IRCConnection
from pyylmao.adapters.irc_history import HistoryWriter
from pyylmao.adapters.irc_protocol import Hostmask as NickMask, IRCEvent, EventType, parse_events
from pyylmao.config import load_config
from pyylmao.runner import process_message
from pyylmao.routing import _drain_outbox, _send_line, parse_duration
from pyylmao.logger import set_irc_sender, get_log_channels
from pyylmao.connector import _register_connection_provider
from pyylmao.kv.backends.sqlite import KvContext
from pyylmao.chat_history import ChatMessage, get_chat_history_store

logger = logging.getLogger(__name__)
bot: Optional[PyylmaoIRCBot] = None


def get_current_user_prefix(channel: str, nickname: str) -> str:
    return bot._get_user_prefix(channel, nickname) if bot is not None else ''

class IRCAdapter(Adapter):
    def __init__(self):
        super().__init__(name="irc")
        self.bot_instance: Optional[PyylmaoIRCBot] = None
        self.history = get_chat_history_store()
        self._history_writer = HistoryWriter(self.history)

    def start(self):
        global bot
        self.bot_instance = PyylmaoIRCBot(adapter=self)
        bot = self.bot_instance
        try:
            self.bot_instance.start()
        finally:
            self.close_history()

    def close_history(self):
        self._history_writer.close()

    def log_history(self, channel: str, nick: str, text: str, role: str = "user", **kwargs):
        """Queue a snapshot for the dedicated chat-history database."""
        if not self.bot_instance:
            return
        try:
            self._history_writer.submit(ChatMessage.from_mapping({
                "ts": int(time.time()),
                "role": role,
                "channel": channel,
                "nickname": nick,
                "username": kwargs.get("username") or kwargs.get("user", ""),
                "hostname": kwargs.get("hostname") or kwargs.get("host", ""),
                "message": text,
                "model": kwargs.get("model", ""),
                "event_type": kwargs.get("event_type", "pubmsg"),
                "prefix": kwargs.get("prefix", ""),
                "msg_id": kwargs.get("msg_id", ""),
                "reply_to": kwargs.get("reply_to", ""),
                "target": kwargs.get("target", ""),
            }))
        except Exception:
            logger.error(f"Failed to log history for {channel}", exc_info=True)

    def send_message(self, target: str, text: str):
        if self.bot_instance and self.bot_instance.connection:
            # Send on the IRC connection subject to rate limits.
            _send_line(target, text, bypass=False)

            try:
                nickname = self.bot_instance.connection.get_nickname()
                prefix = get_current_user_prefix(target, nickname)
                self.log_history(
                    channel=target,
                    nick=nickname,
                    text=text,
                    role="bot",
                    prefix=prefix,
                )
            except Exception:
                logger.exception("Failed to queue outgoing history for %s", target)

    def join_channel(self, channel: str):
        if self.bot_instance and self.bot_instance.connection:
            self.bot_instance.connection.join(channel)

    def get_connection(self) -> Any:
        return self.bot_instance.connection if self.bot_instance else None

    def get_channels(self) -> List[str]:
        if self.bot_instance:
            return list(self.bot_instance.channels.keys())
        return []

class ChannelState:
    """Snapshot of ircstates membership for existing command consumers."""
    def __init__(self, channel):
        self.topic = channel.topic
        self.mode_users = {}
        self._users = []
        for user in list(channel.users.values()):
            self._users.append(user.nickname)
            for mode in set(user.modes):
                self.mode_users.setdefault(mode, set()).add(user.nickname)

    def users(self):
        return self._users[:]

    def owners(self):
        return self.mode_users.get('q', set())

    def admins(self):
        return self.mode_users.get('a', set())

    def opers(self):
        return self.mode_users.get('o', set())

    def halfops(self):
        return self.mode_users.get('h', set())

    def voiced(self):
        return self.mode_users.get('v', set())


class PyylmaoIRCServer(Server):
    def __init__(self, owner, name):
        super().__init__(owner, name)
        self.owner = owner
        self._raw_bytes = b''

    def recv(self, data):
        lines = super().recv(data)
        pieces = (self._raw_bytes + data).split(b'\n')
        self._raw_bytes = pieces.pop()
        for line, raw in zip(lines, pieces):
            line.raw_line = raw.rstrip(b'\r').decode('utf8', errors='replace')
        return lines

    def parse_tokens(self, line):
        mask = line.hostmask if line.source is not None else None
        if line.command in ('QUIT', 'NICK') and mask is not None:
            folded = self.casefold(mask.nickname)
            line.affected_channels = [c.name for c in self.channels.values() if folded in c.users]
        return super().parse_tokens(line)

    def send(self, line, priority=SendPriority.DEFAULT):
        if line.command in ('PONG', 'PING', 'CAP', 'AUTHENTICATE', 'QUIT'):
            priority = SendPriority.HIGH
        return super().send(line, priority)

    async def line_read(self, line):
        # ircrobots feeds synthetic outgoing echoes back through this hook.
        mask = line.hostmask if line.source is not None else None
        if (line.command in ('PRIVMSG', 'NOTICE', 'TAGMSG') and mask is not None
                and self.nickname and self.casefold_equals(mask.nickname, self.nickname)):
            return
        try:
            self.owner._handle_line(line)
        except Exception:
            logger.exception('Failed to process IRC %s event', line.command)


class PyylmaoIRCBot(Bot):
    """ircrobots manager retaining pybot's single-network configuration and API."""
    def __init__(self, adapter, *, config=None, loop=None):
        super().__init__()
        self.adapter = adapter
        adapter.bot_instance = self
        self.config = load_config() if config is None else dict(config)
        self.loop = loop if loop is not None else asyncio.new_event_loop()
        self.network = self.config.get('network', 'default')
        self.connection = IRCConnection(self, self.network)
        self.kv = KvContext('pyylmao.irc')
        self.isupport = {}
        self._joined = False
        self._stopping = False
        self._run_task = None
        self.command_loop = None
        self._command_thread = None
        self._user_tracking_cache = {}
        self._server_info = {'nick': self.config['nickname'], 'server': self.config['server'],
                             'port': self.config['port'], 'backend': 'ircrobots'}
        self.kv.set('server_info', self._server_info)
        _register_connection_provider(lambda: self.connection)

    @property
    def server(self):
        return self.servers.get(self.network)

    @property
    def channels(self):
        if self.server is None:
            return {}
        return {c.name: ChannelState(c) for c in list(self.server.channels.values())}

    def create_server(self, name):
        if name != self.network:
            raise ValueError('Configure one pybot network until routing, history, and ACL identities are network-scoped')
        return PyylmaoIRCServer(self, name)

    def connection_parameters(self):
        cfg = self.config
        nick = cfg['nickname']
        password = cfg.get('sasl_password')
        username = cfg.get('sasl_username') or cfg.get('sasl_nickname') or cfg.get('sasl_user') or nick
        use_tls = cfg.get('tls', cfg.get('ssl', int(cfg['port']) == 6697))
        tls = None
        if use_tls:
            tls = TLSVerifyChain() if cfg.get('tls_verify', True) else TLSNoVerify()
        return ConnectionParams(
            nick, cfg['server'], int(cfg['port']), tls=tls,
            username=cfg.get('username') or nick, realname=cfg.get('realname') or nick,
            bindhost=cfg.get('bindhost'), password=cfg.get('server_password'),
            sasl=SASLUserPass(username, password) if password else None,
            reconnect=float(cfg.get('reconnect_delay', 5)),
        )

    async def disconnected(self, server):
        try:
            await server.disconnect()
        except OSError:
            logger.debug('Disconnected IRC socket was already closed', exc_info=True)
        self._joined = False
        self._user_tracking_cache.clear()
        self._dispatch_event('disconnect', '', '', '', raw_event=IRCEvent(EventType('disconnect')))
        if not self._stopping:
            logger.warning('IRC disconnected; reconnecting')
            await super().disconnected(server)

    async def run_async(self):
        if asyncio.get_running_loop() is not self.loop:
            raise RuntimeError('run_async must run on the configured IRC event loop')
        if self._stopping:
            return
        self._run_task = asyncio.current_task()
        params = self.connection_parameters()
        self.command_loop = asyncio.new_event_loop()
        self._command_thread = threading.Thread(target=self._run_commands, daemon=True,
                                                name='irc-command-dispatch')
        self._command_thread.start()
        ticker = None
        try:
            while not self._stopping:
                try:
                    async with asyncio.timeout(float(self.config.get('connect_timeout', 30))):
                        await self.add_server(self.network, params)
                    break
                except (OSError, TimeoutError):
                    logger.exception('IRC connection failed; retrying')
                    await asyncio.sleep(params.reconnect)
            ticker = self.loop.create_task(self._drain_messages())
            await super().run()
        finally:
            if ticker is not None:
                ticker.cancel()
                await asyncio.gather(ticker, return_exceptions=True)
            for server in tuple(self.servers.values()):
                if getattr(server, '_writer', None) is not None:
                    try:
                        await server.disconnect()
                    except OSError:
                        logger.debug('IRC socket was already closed', exc_info=True)
            self.command_loop.call_soon_threadsafe(self.command_loop.stop)
            await asyncio.to_thread(self._command_thread.join, 5)

    def _run_commands(self):
        """Keep synchronous reload/handler work away from the socket loop."""
        loop = self.command_loop
        asyncio.set_event_loop(loop)
        try:
            loop.run_forever()
        finally:
            tasks = asyncio.all_tasks(loop)
            for task in tasks:
                task.cancel()
            loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.close()

    async def _drain_messages(self):
        while True:
            if self.connection.is_connected():
                _drain_outbox()
            await asyncio.sleep(.05)

    def start(self):
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self.run_async())
        finally:
            pending = asyncio.all_tasks(self.loop)
            for task in pending:
                task.cancel()
            self.loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            self.loop.run_until_complete(self.loop.shutdown_asyncgens())
            self.loop.close()

    async def aclose(self):
        self._stopping = True
        if self._run_task is not None and self._run_task is not asyncio.current_task():
            self._run_task.cancel()
            await asyncio.gather(self._run_task, return_exceptions=True)

    def stop(self):
        if not self.loop.is_running():
            return None
        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            current = None
        return (self.loop.create_task(self.aclose()) if current is self.loop else
                asyncio.run_coroutine_threadsafe(self.aclose(), self.loop))

    def _handle_line(self, line):
        chantypes = ''.join(self.server.isupport.chantypes) if self.server else '#&'
        events = parse_events(line, chantypes=chantypes)
        if self._wants_raw_messages():
            self._dispatch_irc_event(IRCEvent(
                EventType('all_raw_messages'), arguments=[events[0].raw_line],
                raw_line=events[0].raw_line, line=line))
        for event in events:
            hook = getattr(self, 'on_' + event.type, None)
            if hook is not None:
                hook(self.connection, event)
            if event.type != 'pubmsg':
                self._dispatch_irc_event(event)

    def _wants_raw_messages(self):
        from pyylmao.config import get_config
        from pyylmao.loader import commands, handlers
        modules = list(handlers.values()) + [commands[name] for name in get_config().get('enabled', []) if name in commands]
        return any('all_raw_messages' in module.triggers for module in modules)

    def on_ctcp(self, connection, event):
        if not event.arguments:
            return
        command, _, argument = event.arguments[0].partition(' ')
        response = {'VERSION': 'pyylmao / ircrobots', 'TIME': time.ctime()}.get(command)
        if command == 'PING':
            response = argument
        if response is not None:
            connection.ctcp_reply(event.source.nick, command + ' ' + response)

    def _dispatch_irc_event(self, event):
        """Forward every parsed IRC event using the command event interface."""
        event_type = str(event.type).lower()
        source = str(event.source or "")
        mask = NickMask(source)
        target = str(event.target or "")
        arguments = event.arguments or []
        channel = target if bool(target and target[0] in (self.server.isupport.chantypes if self.server else '#&')) else ""
        text = " ".join(str(arg) for arg in arguments)

        if event_type in ("privmsg", "privnotice", "ctcp", "ctcpreply", "action"):
            channel = channel or mask.nick
        if event_type in ("join", "nick", "ping"):
            text = target
        elif event_type == "kick":
            target = str(arguments[0]) if arguments else ""
            text = str(arguments[1]) if len(arguments) > 1 else ""
        elif event_type == "invite":
            target = str(arguments[0]) if arguments else ""
            text = target

        self._dispatch_event(
            event_type=event_type,
            text=text,
            channel=channel,
            nickname=mask.nick,
            username=mask.user or "",
            hostname=mask.host or "",
            target=target,
            raw_event=event,
        )

    def _nickserv_credentials(self):
        cfg = self.config
        legacy = cfg.get('nickserv')
        legacy_user = None
        legacy_pw = None
        if isinstance(legacy, dict):
            legacy_user = legacy.get('username') or legacy.get('user') or legacy.get('account')
            legacy_pw = legacy.get('password') or legacy.get('pass')
        elif isinstance(legacy, str) and legacy:
            legacy_pw = legacy
        user = cfg.get('nickserv_username') or cfg.get('nickserv_user') or legacy_user or ''
        pw = cfg.get('nickserv_password') or legacy_pw or ''
        return str(user).strip(), str(pw)

    def on_welcome(self, connection, event):
        logger.info("IRC Connected: RPL_WELCOME")

        self._server_info['nick'] = connection.get_nickname()
        self.kv.set('server_info', self._server_info)
        self.kv.set('channels', {})
        rate = self.config.get('irc_throttle') or self.config.get('rate_limit') or {}
        if self.server is not None:
            self.server.set_throttle(int(rate.get('lines', 120)), parse_duration(rate.get('period', '1 second'), 1))

        # Configure TCP Keep-Alive
        try:
            import socket
            sock = connection.socket
            if sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                # On Linux, set keepalive idle to 60 seconds, interval to 10 seconds, probes to 5
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 60)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 10)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 5)
                logger.info("Successfully configured TCP KeepAlive on IRC socket")
        except Exception as e:
            logger.warning(f"Failed to set TCP KeepAlive: {e}")

        try:
            set_irc_sender(_send_line)
        except Exception: pass

        ns_user, ns_pw = self._nickserv_credentials()
        if ns_pw:
            logger.info("IDENTIFYing to NickServ…")
            identify_cmd = f"IDENTIFY {ns_user} {ns_pw}" if ns_user else f"IDENTIFY {ns_pw}"
            connection.privmsg('NickServ', identify_cmd)
        else:
            self._join_channels(connection)

    def on_396(self, connection, event):
        _, ns_pw = self._nickserv_credentials()
        if ns_pw and not self._joined:
            self._join_channels(connection)

    def on_login_failed(self, connection, event):
        logger.error(f"IRC login/SASL failed: {event.arguments}")

    def on_saslsuccess(self, connection, event):
        logger.info("IRC SASL authentication successful")

    def on_saslfail(self, connection, event):
        logger.error(f"IRC SASL authentication failed: {event.arguments}")

    def _join_channels(self, connection):
        joined = set()
        for chan in self.config['channels']:
            logger.info(f"--> JOIN {chan}")
            connection.join(chan)
            connection.names([chan])
            joined.add(chan)
        try:
            for chan in get_log_channels():
                if chan and chan not in joined:
                    logger.info(f"--> JOIN {chan} (log channel)")
                    connection.join(chan)
                    connection.names([chan])
        except Exception: pass
        self._joined = True

    def _track_user(self, source_string: str):
        if not source_string:
            return
        try:
            mask = NickMask(source_string)
            nickname = mask.nick
            username = mask.user
            hostname = mask.host
            if not nickname:
                return

            now = int(time.time())

            # Check cache to throttle SQLite writes
            cached = self._user_tracking_cache.get(nickname)
            if cached:
                last_db_write = cached.get("_last_db_write", 0)
                if (cached.get("username") == username and
                    cached.get("hostname") == hostname and
                    (now - last_db_write) < 60):
                    # Cache hit! Only update last_seen in memory, skip SQLite write.
                    cached["last_seen"] = now
                    return

            # Cache miss or time to write: load existing record
            if cached:
                existing = cached
            else:
                res = self.kv.get(["users", nickname])
                existing = res.expect() if res.success else None

            previous_nicks = []
            if isinstance(existing, dict):
                previous_nicks = existing.get("previous_nicknames", [])

            record = {
                "nickname": nickname,
                "username": username or (existing.get("username", "") if existing else ""),
                "hostname": hostname or (existing.get("hostname", "") if existing else ""),
                "previous_nicknames": previous_nicks,
                "last_seen": now,
                "_last_db_write": now
            }

            self._user_tracking_cache[nickname] = record
            self.kv.set(["users", nickname], record)
        except Exception:
            logger.error(f"Error tracking user state for {source_string}", exc_info=True)

    def _track_nick_change(self, old_source: str, new_nick: str):
        if not old_source or not new_nick:
            return
        try:
            mask = NickMask(old_source)
            old_nick = mask.nick
            username = mask.user
            hostname = mask.host
            if not old_nick:
                return

            now = int(time.time())

            # Check cache or load from SQLite
            cached = self._user_tracking_cache.get(old_nick)
            if cached:
                existing = cached
            else:
                res = self.kv.get(["users", old_nick])
                existing = res.expect() if res.success else None

            previous_nicks = []
            if isinstance(existing, dict):
                previous_nicks = existing.get("previous_nicknames", [])

            if old_nick not in previous_nicks:
                previous_nicks.append(old_nick)

            new_record = {
                "nickname": new_nick,
                "username": username or (existing.get("username", "") if existing else ""),
                "hostname": hostname or (existing.get("hostname", "") if existing else ""),
                "previous_nicknames": previous_nicks,
                "last_seen": now,
                "_last_db_write": now
            }

            # Update cache: remove old nickname, save new
            self._user_tracking_cache.pop(old_nick, None)
            self._user_tracking_cache[new_nick] = new_record

            self.kv.set(["users", new_nick], new_record)
            if old_nick != new_nick:
                self.kv.delete(["users", old_nick])
        except Exception:
            logger.error(f"Error tracking nick change from {old_source} to {new_nick}", exc_info=True)

    def _mode_to_prefix(self, mode: str) -> str:
        if self.server is not None:
            return self.server.isupport.prefix.from_mode(mode) or ''
        if 'prefix' not in self.isupport:
            return ""
        for prefix_char, prefix_mode in self.isupport['prefix'].items():
            if mode == prefix_mode:
                return prefix_char
        return ""

    def _get_user_prefix(self, channel, nickname):
        server = self.server
        if server is None:
            return ''
        channel_state = server.channels.get(server.casefold(channel))
        user = channel_state.users.get(server.casefold(nickname)) if channel_state else None
        if user is not None:
            for mode, prefix in zip(server.isupport.prefix.modes, server.isupport.prefix.prefixes):
                if mode in user.modes:
                    return prefix
        return ''

    def _log_channel_event(self, channel: str, nick: str, text: str, event_type: str = "pubmsg", **kwargs):
        """Log an IRC event to persistent history."""
        try:
            prefix = self._get_user_prefix(channel, nick) if channel else ""
            self.adapter.log_history(
                channel=channel,
                nick=nick,
                text=text,
                role="event",
                event_type=event_type,
                prefix=prefix,
                **kwargs
            )
        except Exception:
            logger.error(f"Failed to log {event_type} event for {channel}", exc_info=True)

    def _update_channel_state(self, channel_name):
        native = self.server.channels.get(self.server.casefold(channel_name)) if self.server else None
        if native is None:
            self.kv.delete(["channels", channel_name])
            return

        channel_name = native.name
        c = ChannelState(native)
        users = {}
        for nick in c.users():
            modes = []
            if nick in c.owners(): modes.append('q')
            if nick in c.admins(): modes.append('a')
            if nick in c.opers(): modes.append('o')
            if nick in c.halfops(): modes.append('h')
            if nick in c.voiced(): modes.append('v')

            users[nick] = {
                "modes": modes,
                "prefix": self._mode_to_prefix(modes[0]) if modes else '',
            }
        self.kv.set(["channels", channel_name, "users"], users)

    def on_currenttopic(self, connection, event):
        channel = event.arguments[0]
        topic = event.arguments[1]
        self.kv.set(["channels", channel, "topic"], topic)
        self._update_channel_state(channel)

    def on_topic(self, connection, event):
        channel = event.target
        topic = event.arguments[0]
        self.kv.set(["channels", channel, "topic"], topic)
        self._update_channel_state(channel)
        mask = NickMask(event.source)
        self._log_channel_event(channel, mask.nick, topic, event_type="topic")

    def on_join(self, connection, event):
        self._track_user(event.source)
        mask = NickMask(event.source)
        self._update_channel_state(event.target)
        self._log_channel_event(event.target, mask.nick, event.target, event_type="join", user=mask.user, host=mask.host)

    def on_part(self, connection, event):
        self._track_user(event.source)
        self._update_channel_state(event.target)

        mask = NickMask(event.source)
        reason = event.arguments[0] if event.arguments else ""
        self._log_channel_event(event.target, mask.nick, reason, event_type="part", user=mask.user, host=mask.host)

    def on_kick(self, connection, event):
        self._track_user(event.source)
        self._update_channel_state(event.target)

        mask = NickMask(event.source)
        kicked_nick = event.arguments[0]
        reason = event.arguments[1] if len(event.arguments) > 1 else ""
        self._log_channel_event(event.target, mask.nick, reason, event_type="kick", target=kicked_nick)

    def on_quit(self, connection, event):
        self._track_user(event.source)
        mask = NickMask(event.source)
        reason = event.arguments[0] if event.arguments else ""
        for chan in getattr(event.line, 'affected_channels', ()):
            self._update_channel_state(chan)
            self._log_channel_event(chan, mask.nick, reason, event_type="quit", user=mask.user, host=mask.host)

    def on_nick(self, connection, event):
        self._track_nick_change(event.source, event.target)
        mask = NickMask(event.source)
        new_nick = event.target
        if event.source.nick == self._server_info.get('nick', ''):
            self._server_info['nick'] = str(event.target)
            self.kv.set('server_info.nick', str(event.target))
        for chan in getattr(event.line, 'affected_channels', ()):
            self._update_channel_state(chan)
            self._log_channel_event(chan, mask.nick, new_nick, event_type="nick")

    def on_mode(self, connection, event):
        self._update_channel_state(event.target)
        mask = NickMask(event.source)
        mode_str = " ".join(event.arguments) if event.arguments else ""
        self._log_channel_event(event.target, mask.nick, mode_str, event_type="mode")

    def on_namreply(self, connection, event):
        self._update_channel_state(event.arguments[1])

    def on_featurelist(self, connection, event):
        server = self.server
        if server is not None:
            self.isupport = {key.lower(): value for key, value in server.isupport.raw.items()}
            self.isupport['prefix'] = dict(zip(server.isupport.prefix.prefixes, server.isupport.prefix.modes))
            self.kv.set('server_info.isupport', self.isupport)

    def _dispatch_event(
        self,
        event_type: str,
        text: str,
        channel: str,
        nickname: str,
        username: str = "",
        hostname: str = "",
        target: str = "",
        raw_event: Any = None,
        msg_id: Optional[str] = None
    ):
        if not msg_id:
            msg_id = str(uuid.uuid4())
        msg_event = MessageEvent(
            event_type=event_type,
            text=text,
            channel=channel,
            nickname=nickname,
            username=username,
            hostname=hostname,
            source=str(getattr(raw_event, 'source', '') or ""),
            role="user",
            raw_event=raw_event,
            adapter=self.adapter,
            target=target,
            msg_id=msg_id
        )

        future = asyncio.run_coroutine_threadsafe(
            process_message(msg_event),
            self.command_loop or self.loop
        )

        def report(done):
            if not done.cancelled() and done.exception() is not None:
                logger.error('IRC command dispatch failed: %s', done.exception())

        if future is not None:
            future.add_done_callback(report)

    # ─── Message Handling ────────────────────────────────────────────────────

    def on_pubmsg(self, connection, event):
        self._track_user(event.source)
        mask = NickMask(event.source)
        chan = event.target
        message = event.arguments[0]

        msg_id = str(uuid.uuid4())

        # The adapter queues history on its single bounded writer.
        try:
            prefix = self._get_user_prefix(chan, mask.nick)
            self.adapter.log_history(
                channel=chan,
                nick=mask.nick,
                text=message,
                role="user",
                user=mask.user,
                host=mask.host,
                event_type="pubmsg",
                prefix=prefix,
                msg_id=msg_id
            )
        except Exception:
            logger.exception("Failed to queue incoming history for %s", chan)

        self._dispatch_event(
            event_type="pubmsg",
            text=message,
            channel=chan,
            nickname=mask.nick,
            username=mask.user,
            hostname=mask.host,
            target=event.target,
            raw_event=event,
            msg_id=msg_id
        )

    def on_privmsg(self, connection, event):
        self._track_user(event.source)

