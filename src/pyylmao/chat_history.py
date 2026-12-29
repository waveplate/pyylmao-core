"""Persistent, queryable chat history kept separate from the general KV store."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Optional, Sequence

logger = logging.getLogger(__name__)

_KNOWN_FIELDS = {
    "id", "ts", "channel", "role", "nick", "nickname", "identity", "ident",
    "real_nickname", "real_nick", "user", "username", "host", "hostname",
    "message", "text", "model", "event_type", "prefix", "msg_id", "reply_to",
    "target", "metadata", "source",
}


def get_chat_history_path() -> str:
    home = Path(os.environ.get("PYYLMAO_HOME", os.getcwd())).expanduser().resolve()
    configured = os.environ.get("CHAT_HISTORY_FILE")
    if configured:
        path = Path(configured).expanduser()
        if not path.is_absolute():
            path = home / path
    else:
        data_dir = Path(os.environ.get("PYYLMAO_DATA_DIR", str(home))).expanduser()
        if not data_dir.is_absolute():
            data_dir = home / data_dir
        path = data_dir / "chat_history.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    return str(path.resolve())


@dataclass(frozen=True)
class ChatMessage:
    ts: int
    channel: str
    message: str
    role: str = "user"
    nickname: str = ""
    identity: str = ""
    real_nickname: str = ""
    username: str = ""
    hostname: str = ""
    model: str = ""
    event_type: str = "pubmsg"
    prefix: str = ""
    msg_id: str = ""
    reply_to: str = ""
    target: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)
    id: Optional[int] = None

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any], *, channel: str = "") -> "ChatMessage":
        metadata = value.get("metadata")
        if not isinstance(metadata, Mapping):
            metadata = {key: item for key, item in value.items() if key not in _KNOWN_FIELDS}
        raw_nick = str(value.get("nickname") or value.get("nick") or "")
        real_nick = str(value.get("real_nickname") or value.get("real_nick") or raw_nick)
        identity = str(value.get("identity") or value.get("ident") or "")
        return cls(
            id=int(value["id"]) if value.get("id") is not None else None,
            ts=int(value.get("ts") or time.time()),
            channel=str(value.get("channel") or channel),
            role=str(value.get("role") or "user"),
            nickname=raw_nick,
            identity=identity,
            real_nickname=real_nick,
            username=str(value.get("username") or value.get("user") or ""),
            hostname=str(value.get("hostname") or value.get("host") or ""),
            message=str(value.get("message") or value.get("text") or ""),
            model=str(value.get("model") or ""),
            event_type=str(value.get("event_type") or "pubmsg"),
            prefix=str(value.get("prefix") or ""),
            msg_id=str(value.get("msg_id") or ""),
            reply_to=str(value.get("reply_to") or ""),
            target=str(value.get("target") or ""),
            metadata=dict(metadata),
        )

    def as_dict(self, *, legacy_names: bool = False) -> dict[str, Any]:
        result = {
            "id": self.id,
            "ts": self.ts,
            "channel": self.channel,
            "role": self.role,
            "nickname": self.nickname,
            "identity": self.identity,
            "real_nickname": self.real_nickname or self.nickname,
            "username": self.username,
            "hostname": self.hostname,
            "message": self.message,
            "model": self.model,
            "event_type": self.event_type,
            "prefix": self.prefix,
            "msg_id": self.msg_id,
            "reply_to": self.reply_to,
            "target": self.target,
            **dict(self.metadata),
        }
        if legacy_names:
            result["nick"] = result.pop("nickname")
            result["real_nick"] = result.pop("real_nickname")
            result["user"] = result.pop("username")
            result["host"] = result.pop("hostname")
            result.pop("channel", None)
            result.pop("id", None)
        return result


class ChatHistoryStore:
    """SQLite-backed message archive with indexed recent and text queries."""

    def __init__(self, path: Optional[str] = None):
        self.path = str(Path(path or get_chat_history_path()).expanduser().resolve())
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._schema_lock = threading.Lock()
        self._schema_ready = False
        self._ensure_schema()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=30000")
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    def _ensure_schema(self) -> None:
        with self._schema_lock:
            if self._schema_ready:
                return
            connection = self._connect()
            try:
                connection.execute("PRAGMA journal_mode=WAL")
                connection.execute("PRAGMA synchronous=NORMAL")
                connection.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS chat_messages (
                        id INTEGER PRIMARY KEY,
                        ts INTEGER NOT NULL,
                        channel TEXT NOT NULL COLLATE NOCASE,
                        role TEXT NOT NULL,
                        nickname TEXT NOT NULL,
                        identity TEXT NOT NULL DEFAULT '',
                        username TEXT NOT NULL,
                        hostname TEXT NOT NULL,
                        message TEXT NOT NULL,
                        model TEXT NOT NULL,
                        event_type TEXT NOT NULL,
                        prefix TEXT NOT NULL,
                        msg_id TEXT NOT NULL,
                        reply_to TEXT NOT NULL,
                        target TEXT NOT NULL,
                        metadata TEXT NOT NULL CHECK (json_valid(metadata)),
                        source TEXT NOT NULL DEFAULT 'live',
                        dedupe_key TEXT UNIQUE
                    );
                    CREATE INDEX IF NOT EXISTS chat_messages_channel_ts
                        ON chat_messages(channel, ts DESC, id DESC);
                    CREATE INDEX IF NOT EXISTS chat_messages_nickname_ts
                        ON chat_messages(nickname COLLATE NOCASE, ts DESC, id DESC);
                    CREATE INDEX IF NOT EXISTS chat_messages_msg_id
                        ON chat_messages(msg_id) WHERE msg_id <> '';
                    CREATE TABLE IF NOT EXISTS chat_invocations (
                        msg_id TEXT PRIMARY KEY,
                        channel TEXT NOT NULL COLLATE NOCASE,
                        ts INTEGER NOT NULL
                    ) WITHOUT ROWID;
                    CREATE INDEX IF NOT EXISTS chat_invocations_channel_ts
                        ON chat_invocations(channel, ts DESC);
                    CREATE TABLE IF NOT EXISTS chat_metadata (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    ) WITHOUT ROWID;
                    """
                )
                columns = [row[1] for row in connection.execute("PRAGMA table_info(chat_messages)").fetchall()]
                if "identity" not in columns:
                    try:
                        connection.execute("ALTER TABLE chat_messages ADD COLUMN identity TEXT NOT NULL DEFAULT ''")
                    except sqlite3.OperationalError:
                        pass
                try:
                    connection.execute(
                        "CREATE INDEX IF NOT EXISTS chat_messages_identity_ts ON chat_messages(identity COLLATE NOCASE, ts DESC, id DESC)"
                    )
                except sqlite3.OperationalError:
                    pass
                backfilled = connection.execute(
                    "SELECT value FROM chat_metadata WHERE key='invocations_backfilled_v1'"
                ).fetchone()
                if not backfilled:
                    connection.execute(
                        """
                        INSERT OR IGNORE INTO chat_invocations(msg_id, channel, ts)
                        SELECT reply_to, channel, MIN(ts)
                        FROM chat_messages
                        WHERE reply_to <> ''
                        GROUP BY reply_to, channel
                        """
                    )
                    connection.execute(
                        "INSERT OR IGNORE INTO chat_metadata(key, value) "
                        "VALUES ('invocations_backfilled_v1', '1')"
                    )
                try:
                    connection.executescript(
                        """
                        CREATE VIRTUAL TABLE IF NOT EXISTS chat_messages_fts USING fts5(
                            message, nickname, username, hostname,
                            content='chat_messages', content_rowid='id'
                        );
                        CREATE TRIGGER IF NOT EXISTS chat_messages_fts_insert AFTER INSERT ON chat_messages BEGIN
                            INSERT INTO chat_messages_fts(rowid, message, nickname, username, hostname)
                            VALUES (new.id, new.message, new.nickname, new.username, new.hostname);
                        END;
                        CREATE TRIGGER IF NOT EXISTS chat_messages_fts_delete AFTER DELETE ON chat_messages BEGIN
                            INSERT INTO chat_messages_fts(chat_messages_fts, rowid, message, nickname, username, hostname)
                            VALUES ('delete', old.id, old.message, old.nickname, old.username, old.hostname);
                        END;
                        CREATE TRIGGER IF NOT EXISTS chat_messages_fts_update AFTER UPDATE ON chat_messages BEGIN
                            INSERT INTO chat_messages_fts(chat_messages_fts, rowid, message, nickname, username, hostname)
                            VALUES ('delete', old.id, old.message, old.nickname, old.username, old.hostname);
                            INSERT INTO chat_messages_fts(rowid, message, nickname, username, hostname)
                            VALUES (new.id, new.message, new.nickname, new.username, new.hostname);
                        END;
                        """
                    )
                    rebuilt = connection.execute(
                        "SELECT value FROM chat_metadata WHERE key='fts_rebuilt_v1'"
                    ).fetchone()
                    if not rebuilt:
                        connection.execute("INSERT INTO chat_messages_fts(chat_messages_fts) VALUES ('rebuild')")
                        connection.execute(
                            "INSERT OR IGNORE INTO chat_metadata(key, value) VALUES ('fts_rebuilt_v1', '1')"
                        )
                except sqlite3.OperationalError:
                    logger.warning("SQLite FTS5 is unavailable; chat text search will use LIKE")
                self._schema_ready = True
            finally:
                connection.close()

    @staticmethod
    def _row_to_message(row: sqlite3.Row) -> ChatMessage:
        identity = ""
        if "identity" in row.keys():
            identity = str(row["identity"] or "")
        return ChatMessage(
            id=row["id"],
            ts=row["ts"],
            channel=row["channel"],
            role=row["role"],
            nickname=row["nickname"],
            identity=identity,
            real_nickname=row["nickname"],
            username=row["username"],
            hostname=row["hostname"],
            message=row["message"],
            model=row["model"],
            event_type=row["event_type"],
            prefix=row["prefix"],
            msg_id=row["msg_id"],
            reply_to=row["reply_to"],
            target=row["target"],
            metadata=json.loads(row["metadata"]),
        )

    @staticmethod
    def _insert_values(message: ChatMessage, source: str, dedupe_key: Optional[str]):
        return (
            message.ts, message.channel, message.role, message.nickname,
            message.identity,
            message.username, message.hostname, message.message, message.model,
            message.event_type, message.prefix, message.msg_id, message.reply_to,
            message.target,
            json.dumps(dict(message.metadata), ensure_ascii=False, separators=(",", ":")),
            source, dedupe_key,
        )

    def insert(
        self,
        entry: ChatMessage | Mapping[str, Any],
        *,
        source: str = "live",
        dedupe_key: Optional[str] = None,
    ) -> Optional[int]:
        message = entry if isinstance(entry, ChatMessage) else ChatMessage.from_mapping(entry)
        connection = self._connect()
        try:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO chat_messages(
                    ts, channel, role, nickname, identity, username, hostname, message,
                    model, event_type, prefix, msg_id, reply_to, target,
                    metadata, source, dedupe_key
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                self._insert_values(message, source, dedupe_key),
            )
            return int(cursor.lastrowid) if cursor.rowcount else None
        finally:
            connection.close()

    def insert_many(
        self,
        entries: Iterable[tuple[ChatMessage | Mapping[str, Any], Optional[str]]],
        *,
        source: str,
    ) -> int:
        connection = self._connect()
        inserted = 0
        try:
            connection.execute("BEGIN IMMEDIATE")
            for entry, dedupe_key in entries:
                message = entry if isinstance(entry, ChatMessage) else ChatMessage.from_mapping(entry)
                cursor = connection.execute(
                    """
                    INSERT OR IGNORE INTO chat_messages(
                        ts, channel, role, nickname, identity, username, hostname, message,
                        model, event_type, prefix, msg_id, reply_to, target,
                        metadata, source, dedupe_key
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    self._insert_values(message, source, dedupe_key),
                )
                inserted += int(cursor.rowcount > 0)
            connection.execute("COMMIT")
            return inserted
        except Exception:
            connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()

    def import_messages(
        self,
        entries: Iterable[ChatMessage | Mapping[str, Any]],
        *,
        source: str,
        deduplicate: bool = True,
    ) -> int:
        """Bulk-import normalized messages, safely repeatable by default.

        Import adapters only need to turn their source format into ``ChatMessage``
        objects or mappings. Exact duplicate normalized records from the same
        source are ignored when ``deduplicate`` is true.
        """
        def prepared():
            for entry in entries:
                message = entry if isinstance(entry, ChatMessage) else ChatMessage.from_mapping(entry)
                dedupe_key = None
                if deduplicate:
                    canonical = json.dumps(
                        message.as_dict(),
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
                    dedupe_key = f"import:{source}:{digest}"
                yield message, dedupe_key

        return self.insert_many(prepared(), source=source)

    def count(self, *, channel: Optional[str] = None) -> int:
        connection = self._connect()
        try:
            if channel is None:
                row = connection.execute("SELECT COUNT(*) FROM chat_messages").fetchone()
            else:
                row = connection.execute(
                    "SELECT COUNT(*) FROM chat_messages WHERE channel=? COLLATE NOCASE",
                    (channel,),
                ).fetchone()
            return int(row[0])
        finally:
            connection.close()

    def record(self, entry: ChatMessage | Mapping[str, Any]) -> Optional[int]:
        message = entry if isinstance(entry, ChatMessage) else ChatMessage.from_mapping(entry)
        dedupe_key = None
        if message.msg_id:
            dedupe_key = f"live:{message.channel.lower()}:{message.role}:{message.msg_id}"
        return self.insert(message, dedupe_key=dedupe_key)

    def mark_invocation(
        self,
        msg_id: str,
        channel: str,
        *,
        ts: Optional[int] = None,
    ) -> bool:
        """Record that a message invoked the bot, entirely within chat SQLite."""
        msg_id = str(msg_id or "")
        if not msg_id:
            return False
        connection = self._connect()
        try:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO chat_invocations(msg_id, channel, ts)
                VALUES (?, ?, ?)
                """,
                (msg_id, str(channel or ""), int(ts or time.time())),
            )
            return bool(cursor.rowcount)
        finally:
            connection.close()

    def invocation_ids(self, channel: str, *, limit: int = 10000) -> set[str]:
        """Return recent message IDs that invoked the bot in a channel."""
        limit = max(0, int(limit))
        if not limit:
            return set()
        connection = self._connect()
        try:
            rows = connection.execute(
                """
                SELECT msg_id FROM chat_invocations
                WHERE channel=? COLLATE NOCASE
                ORDER BY ts DESC LIMIT ?
                """,
                (channel, limit),
            ).fetchall()
            return {str(row[0]) for row in rows}
        finally:
            connection.close()

    def recent(self, channel: str, limit: int = 200, *, chronological: bool = True) -> list[ChatMessage]:
        limit = max(0, int(limit))
        if not limit:
            return []
        connection = self._connect()
        try:
            rows = connection.execute(
                """
                SELECT * FROM chat_messages
                WHERE channel = ? COLLATE NOCASE
                ORDER BY ts DESC, id DESC LIMIT ?
                """,
                (channel, limit),
            ).fetchall()
        finally:
            connection.close()
        messages = [self._row_to_message(row) for row in rows]
        return list(reversed(messages)) if chronological else messages

    def iter_channel(self, channel: str, *, newest_first: bool = True) -> Iterator[ChatMessage]:
        connection = self._connect()
        order = "DESC" if newest_first else "ASC"
        try:
            cursor = connection.execute(
                f"SELECT * FROM chat_messages WHERE channel=? COLLATE NOCASE ORDER BY ts {order}, id {order}",
                (channel,),
            )
            for row in cursor:
                yield self._row_to_message(row)
        finally:
            connection.close()

    def search_text(self, query: str, *, channel: Optional[str] = None, limit: int = 100) -> list[ChatMessage]:
        connection = self._connect()
        try:
            fts_exists = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chat_messages_fts'"
            ).fetchone()
            if fts_exists:
                sql = """
                    SELECT m.* FROM chat_messages_fts f
                    JOIN chat_messages m ON m.id=f.rowid
                    WHERE chat_messages_fts MATCH ?
                """
                params: list[Any] = [query]
                if channel:
                    sql += " AND m.channel=? COLLATE NOCASE"
                    params.append(channel)
                sql += " ORDER BY m.ts DESC, m.id DESC LIMIT ?"
                params.append(max(0, int(limit)))
                rows = connection.execute(sql, params).fetchall()
            else:
                sql = "SELECT * FROM chat_messages WHERE message LIKE ?"
                params = [f"%{query}%"]
                if channel:
                    sql += " AND channel=? COLLATE NOCASE"
                    params.append(channel)
                sql += " ORDER BY ts DESC, id DESC LIMIT ?"
                params.append(max(0, int(limit)))
                rows = connection.execute(sql, params).fetchall()
            return [self._row_to_message(row) for row in rows]
        finally:
            connection.close()

    def search_regex(
        self,
        channel: str,
        queries: Sequence[Mapping[str, str]],
        *,
        limit: int = 1000,
    ) -> list[ChatMessage]:
        aliases = {
            "nick": "nickname", "nickname": "nickname",
            "identity": "identity", "ident": "identity",
            "real_nick": "real_nickname", "real_nickname": "real_nickname",
            "user": "username", "username": "username",
            "host": "hostname", "hostname": "hostname",
            "msg": "message", "text": "message", "message": "message",
            "type": "event_type", "event_type": "event_type",
            "role": "role", "prefix": "prefix", "target": "target",
        }
        compiled = []
        for query in queries:
            compiled.append({aliases[key.lower()]: re.compile(pattern, re.IGNORECASE) for key, pattern in query.items() if key.lower() in aliases})
        matches = []
        for raw_message in self.iter_channel(channel, newest_first=True):
            raw_nick = raw_message.nickname
            ident = raw_message.identity
            search_nick = ident if ident else raw_nick

            search_message = ChatMessage(
                id=raw_message.id,
                ts=raw_message.ts,
                channel=raw_message.channel,
                role=raw_message.role,
                nickname=search_nick,
                identity=ident,
                real_nickname=raw_nick,
                username=raw_message.username,
                hostname=raw_message.hostname,
                message=raw_message.message,
                model=raw_message.model,
                event_type=raw_message.event_type,
                prefix=raw_message.prefix,
                msg_id=raw_message.msg_id,
                reply_to=raw_message.reply_to,
                target=raw_message.target,
                metadata=raw_message.metadata,
            )

            for query in compiled:
                if all(regex.search(str(getattr(search_message, field) or "")) for field, regex in query.items()):
                    matches.append(search_message)
                    break
            if len(matches) >= limit:
                break
        return matches

    def count_regex(
        self,
        channel: str,
        queries: Optional[Sequence[Mapping[str, str]]] = None,
    ) -> int:
        """Count matching messages for a channel with regex query groups.

        If queries is omitted or empty, returns the total message count for the channel.
        """
        if not queries:
            return self.count(channel=channel)

        aliases = {
            "nick": "nickname", "nickname": "nickname",
            "identity": "identity", "ident": "identity",
            "real_nick": "real_nickname", "real_nickname": "real_nickname",
            "user": "username", "username": "username",
            "host": "hostname", "hostname": "hostname",
            "msg": "message", "text": "message", "message": "message",
            "type": "event_type", "event_type": "event_type",
            "role": "role", "prefix": "prefix", "target": "target",
        }
        compiled = []
        for query in queries:
            compiled.append({aliases[key.lower()]: re.compile(pattern, re.IGNORECASE) for key, pattern in query.items() if key.lower() in aliases})
        
        match_count = 0
        for raw_message in self.iter_channel(channel, newest_first=True):
            raw_nick = raw_message.nickname
            ident = raw_message.identity
            search_nick = ident if ident else raw_nick

            search_message = ChatMessage(
                id=raw_message.id,
                ts=raw_message.ts,
                channel=raw_message.channel,
                role=raw_message.role,
                nickname=search_nick,
                identity=ident,
                real_nickname=raw_nick,
                username=raw_message.username,
                hostname=raw_message.hostname,
                message=raw_message.message,
                model=raw_message.model,
                event_type=raw_message.event_type,
                prefix=raw_message.prefix,
                msg_id=raw_message.msg_id,
                reply_to=raw_message.reply_to,
                target=raw_message.target,
                metadata=raw_message.metadata,
            )

            for query in compiled:
                if all(regex.search(str(getattr(search_message, field) or "")) for field, regex in query.items()):
                    match_count += 1
                    break

        return match_count

    def latest_for_identities(self, channel: str, identities: Sequence[str]) -> Optional[ChatMessage]:
        normalized = [str(value).lower() for value in identities if str(value)]
        if not normalized:
            return None
        placeholders = ",".join("?" for _ in normalized)
        sql = f"""
            SELECT * FROM chat_messages
            WHERE channel=? COLLATE NOCASE AND (
                lower(nickname) IN ({placeholders}) OR
                lower(identity) IN ({placeholders}) OR
                lower(username) IN ({placeholders}) OR
                lower(hostname) IN ({placeholders})
            )
            ORDER BY ts DESC, id DESC LIMIT 1
        """
        connection = self._connect()
        try:
            row = connection.execute(sql, [channel, *normalized, *normalized, *normalized, *normalized]).fetchone()
            return self._row_to_message(row) if row else None
        finally:
            connection.close()

    def context_before(self, message: ChatMessage, limit: int) -> list[ChatMessage]:
        if message.id is None:
            return []
        connection = self._connect()
        try:
            rows = connection.execute(
                """
                SELECT * FROM chat_messages
                WHERE channel=? COLLATE NOCASE
                  AND (ts < ? OR (ts = ? AND id <= ?))
                ORDER BY ts DESC, id DESC LIMIT ?
                """,
                (message.channel, message.ts, message.ts, message.id, max(0, int(limit))),
            ).fetchall()
            return list(reversed([self._row_to_message(row) for row in rows]))
        finally:
            connection.close()

    def migrate_legacy_kv(self) -> int:
        """Import legacy KV history once, then remove every chat-history KV key."""
        from pyylmao.kv import KvContext

        connection = self._connect()
        try:
            migrated = connection.execute(
                "SELECT value FROM chat_metadata WHERE key='legacy_kv_migrated_v1'"
            ).fetchone()
        finally:
            connection.close()

        inserted = 0
        if not migrated:
            irc_kv = KvContext("pyylmao.irc")
            irc_state = irc_kv.get(".", default={}).expect(dict)
            channels = irc_state.get("channels", {})
            if not isinstance(channels, dict):
                channels = {}

            def entries():
                for channel, channel_state in channels.items():
                    if not isinstance(channel_state, dict):
                        continue
                    history = channel_state.get("history", [])
                    if not isinstance(history, list):
                        continue
                    for index, entry in enumerate(history):
                        if not isinstance(entry, Mapping):
                            continue
                        canonical = json.dumps(entry, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:20]
                        dedupe_key = f"legacy-kv:{channel}:{index}:{digest}"
                        yield ChatMessage.from_mapping(entry, channel=str(channel)), dedupe_key

            inserted = self.insert_many(entries(), source="legacy-kv")
            connection = self._connect()
            try:
                connection.execute(
                    "INSERT OR REPLACE INTO chat_metadata(key, value) VALUES ('legacy_kv_migrated_v1', ?)",
                    (json.dumps({"inserted": inserted, "ts": int(time.time())}),),
                )
            finally:
                connection.close()
            logger.info("Migrated %d legacy chat entries into %s", inserted, self.path)

            changed = False
            for channel, channel_state in channels.items():
                if not isinstance(channel_state, dict):
                    continue
                if channel_state.pop("history", None) is not None:
                    changed = True
                if not channel_state:
                    channels[channel] = {}
            if changed:
                irc_state["channels"] = channels
                irc_kv.set(".", irc_state).expect()

        # These are migration cleanup operations, not live history storage.
        KvContext().delete("pyylmao.__history")
        KvContext().delete("chat_recent")
        KvContext().delete("commands.gpt._state.invocations")
        return inserted


_stores: dict[str, ChatHistoryStore] = {}
_stores_lock = threading.Lock()


def get_chat_history_store() -> ChatHistoryStore:
    path = get_chat_history_path()
    with _stores_lock:
        if path not in _stores:
            _stores[path] = ChatHistoryStore(path)
        return _stores[path]


def initialize_chat_history() -> int:
    return get_chat_history_store().migrate_legacy_kv()


__all__ = [
    "ChatHistoryStore",
    "ChatMessage",
    "get_chat_history_path",
    "get_chat_history_store",
    "initialize_chat_history",
]
