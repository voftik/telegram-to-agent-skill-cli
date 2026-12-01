"""SQLite database for storing chat messages."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .config import get_db_path

log = logging.getLogger(__name__)

_CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS messages (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    platform      TEXT    NOT NULL DEFAULT 'telegram',
    chat_id       INTEGER NOT NULL,
    chat_name     TEXT,
    msg_id        INTEGER NOT NULL,
    sender_id     INTEGER,
    sender_name   TEXT,
    content       TEXT,
    timestamp     TEXT    NOT NULL,
    raw_json      TEXT,
    UNIQUE(platform, chat_id, msg_id)
);
"""

_CREATE_INDEX = """
CREATE INDEX IF NOT EXISTS idx_messages_chat_ts ON messages(chat_id, timestamp);
CREATE INDEX IF NOT EXISTS idx_messages_content ON messages(content);
CREATE INDEX IF NOT EXISTS idx_messages_sender ON messages(sender_name);
"""

# Schema v2: attachments, links, threads, FTS5 (fork additions).
# Schema v3: sync_gaps — gap-safe incremental sync cursors (#22).
# Schema v4: chat_sync_state + sync_meta — delta refresh (only changed chats).
_SCHEMA_VERSION = 4

_MIGRATION_V4_STATEMENTS = [
    # Per-dialog checkpoint for delta refresh. seen_top_id is the dialog's
    # top message id at the last enumeration; synced_top_id is the newest id
    # a sync has fully covered. seen > synced means "changed, not yet
    # fetched" — the chat stays pending across passes until a sync lands.
    """CREATE TABLE IF NOT EXISTS chat_sync_state (
        chat_id       INTEGER PRIMARY KEY,
        chat_name     TEXT,
        seen_top_id   INTEGER NOT NULL DEFAULT 0,
        synced_top_id INTEGER NOT NULL DEFAULT 0,
        seen_at       TEXT,
        synced_at     TEXT
    )""",
    "CREATE TABLE IF NOT EXISTS sync_meta (key TEXT PRIMARY KEY, value TEXT)",
]

_MIGRATION_V3_STATEMENTS = [
    """CREATE TABLE IF NOT EXISTS sync_gaps (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_id    INTEGER NOT NULL,
        from_id    INTEGER NOT NULL,
        to_id      INTEGER NOT NULL,
        kind       TEXT    NOT NULL DEFAULT 'gap',
        created_at TEXT,
        UNIQUE(chat_id, from_id, to_id, kind)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_sync_gaps_chat ON sync_gaps(chat_id, kind)",
]

_MIGRATION_V2_STATEMENTS = [
    """CREATE TABLE IF NOT EXISTS attachments (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_id       INTEGER NOT NULL,
        msg_id        INTEGER NOT NULL,
        kind          TEXT    NOT NULL,
        file_name     TEXT,
        mime_type     TEXT,
        size_bytes    INTEGER,
        sha256        TEXT,
        local_path    TEXT,
        text_path     TEXT,
        transcript_path TEXT,
        downloaded_at TEXT,
        UNIQUE(chat_id, msg_id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_attachments_chat ON attachments(chat_id, kind)",
    """CREATE TABLE IF NOT EXISTS links (
        id        INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_id   INTEGER NOT NULL,
        msg_id    INTEGER NOT NULL,
        url       TEXT    NOT NULL,
        fetch_url TEXT,
        kind      TEXT    NOT NULL DEFAULT 'web',
        UNIQUE(chat_id, msg_id, url)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_links_chat ON links(chat_id, kind)",
]

_MIGRATION_FTS_STATEMENTS = [
    """CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
        content,
        content='messages',
        content_rowid='id',
        tokenize='unicode61 remove_diacritics 2'
    )""",
    """CREATE TRIGGER IF NOT EXISTS messages_fts_ai AFTER INSERT ON messages BEGIN
        INSERT INTO messages_fts(rowid, content) VALUES (new.id, coalesce(new.content, ''));
    END""",
    """CREATE TRIGGER IF NOT EXISTS messages_fts_ad AFTER DELETE ON messages BEGIN
        INSERT INTO messages_fts(messages_fts, rowid, content)
        VALUES ('delete', old.id, coalesce(old.content, ''));
    END""",
    """CREATE TRIGGER IF NOT EXISTS messages_fts_au AFTER UPDATE OF content ON messages BEGIN
        INSERT INTO messages_fts(messages_fts, rowid, content)
        VALUES ('delete', old.id, coalesce(old.content, ''));
        INSERT INTO messages_fts(rowid, content) VALUES (new.id, coalesce(new.content, ''));
    END""",
]


def _migrate(conn: sqlite3.Connection) -> None:
    """Bring the database up to _SCHEMA_VERSION — concurrency- and
    crash-safe (#25).

    The whole migration runs inside BEGIN IMMEDIATE: concurrent openers
    queue on the write lock (busy_timeout) and re-check the actual state
    once they get it, so parallel opens of an old database converge on one
    correct schema instead of racing ALTER TABLE. A crash at any point
    rolls the transaction back; user_version is set only at the end.
    """
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version >= _SCHEMA_VERSION:
        _ensure_fts_complete(conn)
        return

    # BEGIN IMMEDIATE can return SQLITE_BUSY immediately (deadlock
    # detection bypasses busy_timeout) — retry with a small backoff.
    import time as _time

    for attempt in range(60):
        try:
            conn.execute("BEGIN IMMEDIATE")
            break
        except sqlite3.OperationalError as e:
            if "locked" not in str(e) or attempt == 59:
                raise
            _time.sleep(0.05 * (attempt % 10 + 1))
    try:
        # Re-check under the write lock — another process may have migrated
        # while we were waiting.
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version < _SCHEMA_VERSION:
            cols = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
            if "reply_to_msg_id" not in cols:
                conn.execute("ALTER TABLE messages ADD COLUMN reply_to_msg_id INTEGER")
            if "has_media" not in cols:
                conn.execute(
                    "ALTER TABLE messages ADD COLUMN has_media INTEGER NOT NULL DEFAULT 0"
                )
            for stmt in (
                _MIGRATION_V2_STATEMENTS
                + _MIGRATION_FTS_STATEMENTS
                + _MIGRATION_V3_STATEMENTS
                + _MIGRATION_V4_STATEMENTS
            ):
                conn.execute(stmt)
            conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    _ensure_fts_complete(conn)


def _ensure_fts_complete(conn: sqlite3.Connection) -> None:
    """Detect and repair an incomplete external-content FTS index (#25).

    A crash between creating messages_fts and finishing its rebuild leaves
    rows unindexed; row-count mismatch is cheap to check and definitive.
    """
    try:
        msg_count = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        # For an external-content FTS5 table COUNT(*) on the table itself
        # reads the *content* table and always matches; the docsize shadow
        # table is the real count of indexed documents.
        fts_count = conn.execute("SELECT COUNT(*) FROM messages_fts_docsize").fetchone()[0]
    except sqlite3.Error as e:
        log.warning("FTS integrity check failed: %s", e)
        return
    if msg_count != fts_count:
        log.warning("rebuilding FTS index (%d messages, %d indexed)", msg_count, fts_count)
        conn.execute("INSERT INTO messages_fts(messages_fts) VALUES ('rebuild')")
        conn.commit()


_CHANNEL_MARK = 1_000_000_000_000


def _chat_id_candidates(chat_id: int) -> list[int]:
    """All marked-ID forms a user-supplied number may refer to (#21).

    The database stores Telethon marked IDs (user 123 / basic group -123 /
    channel -(10^12+123)). A bare positive input is ambiguous, so lookups
    try every marked form; a negative (marked) input also tries its bare
    form so legacy rows keep resolving until their lazy migration runs.
    """
    if chat_id < 0:
        bare = -chat_id
        if bare > _CHANNEL_MARK:
            bare -= _CHANNEL_MARK
        return [chat_id, bare]
    return [chat_id, -chat_id, -(_CHANNEL_MARK + chat_id)]


class MessageDB:
    """SQLite message store with context manager support."""

    def __init__(self, db_path: Path | str | None = None):
        if db_path is None:
            self.db_path = get_db_path()
        else:
            self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        # Unicode-correct case-insensitive matching for the LIKE fallback:
        # SQLite's LIKE folds ASCII only, so «проект» misses «Проекта» (#38).
        self.conn.create_function(
            "py_casefold", 1, lambda s: s.casefold() if s is not None else None
        )
        from .config import harden_path

        # chmod before WAL side-files appear — they inherit these modes (#28)
        harden_path(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout = 30000")
        # The whole open sequence (WAL switch, base DDL, migration) races
        # with concurrent openers; each step is idempotent, so retrying on
        # immediate-BUSY (deadlock detection skips busy_timeout) is safe.
        import time as _time

        for attempt in range(60):
            try:
                self.conn.execute("PRAGMA journal_mode=WAL")
                self.conn.executescript(_CREATE_TABLE + _CREATE_INDEX)
                _migrate(self.conn)
                break
            except sqlite3.OperationalError as e:
                if "locked" not in str(e) or attempt == 59:
                    raise
                _time.sleep(0.05 * (attempt % 10 + 1))

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()
        return False

    def find_chats(self, chat_str: str) -> list[dict]:
        """Return chats matching a numeric ID, exact name, or partial name."""
        chats = self.get_chats()

        try:
            candidates = _chat_id_candidates(int(chat_str))
            exact_id_matches = [c for c in chats if c["chat_id"] in candidates]
            if exact_id_matches:
                return exact_id_matches
        except ValueError:
            pass

        exact_name_matches = [
            c for c in chats if c["chat_name"] and c["chat_name"].casefold() == chat_str.casefold()
        ]
        if exact_name_matches:
            return exact_name_matches

        partial_matches = [
            c for c in chats if c["chat_name"] and chat_str.casefold() in c["chat_name"].casefold()
        ]
        return partial_matches

    def resolve_chat_id(self, chat_str: str) -> int | None:
        """Resolve a chat string (name or numeric ID) to a unique database chat_id."""
        matches = self.find_chats(chat_str)
        if len(matches) == 1:
            return matches[0]["chat_id"]
        return None

    def insert_message(
        self,
        *,
        platform: str = "telegram",
        chat_id: int,
        chat_name: str | None,
        msg_id: int,
        sender_id: int | None,
        sender_name: str | None,
        content: str | None,
        timestamp: datetime,
        raw_json: dict[str, Any] | None = None,
        reply_to_msg_id: int | None = None,
        has_media: bool = False,
    ) -> bool:
        """Insert a message, returns True if inserted (not duplicate).

        Duplicates are silently ignored (OR IGNORE); real SQLite errors
        propagate — a storage failure must never look like "0 new" (#23).
        """
        cursor = self.conn.execute(
                """INSERT OR IGNORE INTO messages
                   (
                       platform,
                       chat_id,
                       chat_name,
                       msg_id,
                       sender_id,
                       sender_name,
                       content,
                       timestamp,
                       raw_json,
                       reply_to_msg_id,
                       has_media
                   )
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    platform,
                    chat_id,
                    chat_name,
                    msg_id,
                    sender_id,
                    sender_name,
                    content,
                    timestamp.isoformat(),
                    json.dumps(raw_json, ensure_ascii=False) if raw_json else None,
                    reply_to_msg_id,
                    int(has_media),
                ),
        )
        self.conn.commit()
        return cursor.rowcount > 0

    def insert_batch(self, messages: list[dict], platform: str = "telegram") -> int:
        """Batch insert messages in a single transaction.

        Returns the number of rows actually inserted, excluding duplicates.
        """
        if not messages:
            return 0
        rows = [
            (
                platform,
                m["chat_id"],
                m.get("chat_name"),
                m["msg_id"],
                m.get("sender_id"),
                m.get("sender_name"),
                m.get("content"),
                (
                    m["timestamp"].isoformat()
                    if isinstance(m["timestamp"], datetime)
                    else m["timestamp"]
                ),
                json.dumps(m["raw_json"], ensure_ascii=False) if m.get("raw_json") else None,
                m.get("reply_to_msg_id"),
                int(bool(m.get("has_media"))),
            )
            for m in messages
        ]
        cursor = self.conn.executemany(
            """INSERT OR IGNORE INTO messages
               (
                   platform, chat_id, chat_name, msg_id, sender_id, sender_name,
                   content, timestamp, raw_json, reply_to_msg_id, has_media
               )
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            rows,
        )
        self.conn.commit()
        # rowcount excludes trigger-driven changes (FTS shadow tables),
        # unlike total_changes, and counts only actually inserted rows.
        return max(cursor.rowcount, 0)

    @staticmethod
    def _message_row(m: dict, platform: str = "telegram") -> tuple:
        return (
            platform,
            m["chat_id"],
            m.get("chat_name"),
            m["msg_id"],
            m.get("sender_id"),
            m.get("sender_name"),
            m.get("content"),
            (
                m["timestamp"].isoformat()
                if isinstance(m["timestamp"], datetime)
                else m["timestamp"]
            ),
            json.dumps(m["raw_json"], ensure_ascii=False) if m.get("raw_json") else None,
            m.get("reply_to_msg_id"),
            int(bool(m.get("has_media"))),
        )

    def store_batch(
        self,
        messages: list[dict],
        attachments: list[dict] | None = None,
        links: list[dict] | None = None,
    ) -> int:
        """Atomically store one ingest batch (#23, #24).

        One transaction covers everything: messages are UPSERTed (an edited
        message refreshes its text and the FTS index), the batch's links are
        replaced with the freshly extracted set, attachment metadata is
        upserted without touching download state. Any SQLite error rolls the
        whole batch back and propagates.
        """
        if not messages:
            return 0
        rows = [self._message_row(m) for m in messages]
        keys = sorted({(m["chat_id"], m["msg_id"]) for m in messages})
        with self.conn:
            cur = self.conn.executemany(
                """INSERT INTO messages
                   (
                       platform, chat_id, chat_name, msg_id, sender_id, sender_name,
                       content, timestamp, raw_json, reply_to_msg_id, has_media
                   )
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(platform, chat_id, msg_id) DO UPDATE SET
                       content = excluded.content,
                       sender_name = COALESCE(excluded.sender_name, messages.sender_name),
                       reply_to_msg_id = excluded.reply_to_msg_id,
                       has_media = excluded.has_media
                   WHERE messages.content IS NOT excluded.content""",
                rows,
            )
            stored = max(cur.rowcount, 0)
            # The extracted links of this batch are the fresh truth for these
            # messages — stale links of edited messages must not survive.
            self.conn.executemany(
                "DELETE FROM links WHERE chat_id = ? AND msg_id = ?", keys
            )
            if links:
                self.conn.executemany(
                    """INSERT OR IGNORE INTO links
                       (chat_id, msg_id, url, fetch_url, kind)
                       VALUES (:chat_id, :msg_id, :url, :fetch_url, :kind)""",
                    links,
                )
            if attachments:
                self.conn.executemany(
                    """INSERT INTO attachments
                       (chat_id, msg_id, kind, file_name, mime_type, size_bytes)
                       VALUES (:chat_id, :msg_id, :kind, :file_name, :mime_type, :size_bytes)
                       ON CONFLICT(chat_id, msg_id) DO UPDATE SET
                           kind = excluded.kind,
                           file_name = COALESCE(excluded.file_name, attachments.file_name),
                           mime_type = excluded.mime_type,
                           size_bytes = excluded.size_bytes""",
                    attachments,
                )
        return stored

    def delete_messages(self, chat_id: int, msg_ids: list[int]) -> dict:
        """Cascade-delete messages: rows + FTS (trigger), links, attachments.

        Returns counts and the local file paths of removed attachments so
        the caller can delete them from disk (#24).
        """
        if not msg_ids:
            return {"messages": 0, "attachments": 0, "links": 0, "files": []}
        marks = ",".join("?" * len(msg_ids))
        params = [chat_id, *msg_ids]
        with self.conn:
            file_rows = self.conn.execute(
                f"""SELECT local_path, text_path, transcript_path FROM attachments
                    WHERE chat_id = ? AND msg_id IN ({marks})""",
                params,
            ).fetchall()
            files = [p for r in file_rows for p in r if p]
            msgs = self.conn.execute(
                f"DELETE FROM messages WHERE chat_id = ? AND msg_id IN ({marks})", params
            ).rowcount
            atts = self.conn.execute(
                f"DELETE FROM attachments WHERE chat_id = ? AND msg_id IN ({marks})", params
            ).rowcount
            lnks = self.conn.execute(
                f"DELETE FROM links WHERE chat_id = ? AND msg_id IN ({marks})", params
            ).rowcount
        return {"messages": msgs, "attachments": atts, "links": lnks, "files": files}

    def insert_attachments(self, rows: list[dict]) -> int:
        """Batch insert attachment metadata. Duplicates are ignored."""
        if not rows:
            return 0
        cursor = self.conn.executemany(
            """INSERT OR IGNORE INTO attachments
               (chat_id, msg_id, kind, file_name, mime_type, size_bytes)
               VALUES (:chat_id, :msg_id, :kind, :file_name, :mime_type, :size_bytes)""",
            rows,
        )
        self.conn.commit()
        return max(cursor.rowcount, 0)

    def insert_links(self, rows: list[dict]) -> int:
        """Batch insert shared links. Duplicates are ignored."""
        if not rows:
            return 0
        cursor = self.conn.executemany(
            """INSERT OR IGNORE INTO links
               (chat_id, msg_id, url, fetch_url, kind)
               VALUES (:chat_id, :msg_id, :url, :fetch_url, :kind)""",
            rows,
        )
        self.conn.commit()
        return max(cursor.rowcount, 0)

    def search(
        self,
        keyword: str,
        chat_id: int | None = None,
        sender: str | None = None,
        hours: int | None = None,
        limit: int = 50,
    ) -> list[dict]:
        """Search messages: FTS5 first (prefixes `слово*`, phrases, OR),
        falling back to a LIKE substring scan when FTS finds nothing or
        the query uses characters FTS5 cannot parse."""
        try:
            results = self._search_fts(keyword, chat_id, sender, hours, limit)
        except sqlite3.OperationalError:
            results = []  # fts5 query syntax error — treat as no FTS hits
        if results:
            return results
        return self._search_like(keyword, chat_id, sender, hours, limit)

    def _search_fts(
        self,
        keyword: str,
        chat_id: int | None,
        sender: str | None,
        hours: int | None,
        limit: int,
    ) -> list[dict]:
        query = (
            "SELECT m.* FROM messages_fts f JOIN messages m ON m.id = f.rowid"
            " WHERE messages_fts MATCH ?"
        )
        params: list[Any] = [keyword]
        if chat_id is not None:
            query += " AND m.chat_id = ?"
            params.append(chat_id)
        if sender is not None:
            query += " AND m.sender_name LIKE ?"
            params.append(f"%{sender}%")
        if hours is not None:
            cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
            query += " AND m.timestamp >= ?"
            params.append(cutoff)
        query += " ORDER BY m.timestamp DESC LIMIT ?"
        params.append(limit)
        rows = self.conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]

    def _search_like(
        self,
        keyword: str,
        chat_id: int | None,
        sender: str | None,
        hours: int | None,
        limit: int,
    ) -> list[dict]:
        """Literal substring fallback: Unicode-casefolded, and `%`/`_` in the
        query are plain characters, not wildcards (#38)."""
        query = "SELECT * FROM messages WHERE instr(py_casefold(content), ?) > 0"
        params: list[Any] = [keyword.casefold()]
        if chat_id is not None:
            query += " AND chat_id = ?"
            params.append(chat_id)
        if sender is not None:
            query += " AND instr(py_casefold(sender_name), ?) > 0"
            params.append(sender.casefold())
        if hours is not None:
            cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
            query += " AND timestamp >= ?"
            params.append(cutoff)
        query += " ORDER BY timestamp DESC LIMIT ?"
        params.append(limit)
        rows = self.conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]

    # Guard against pathologically expensive scans: regex runs in Python
    # over candidate rows; the scan is capped and the result says so (#38).
    MAX_REGEX_SCAN = 200_000

    def search_regex(
        self,
        pattern: str,
        chat_id: int | None = None,
        sender: str | None = None,
        hours: int | None = None,
        limit: int = 50,
    ) -> dict:
        """Regex search over the full eligible range, newest first.

        Pages through candidates by keyset (id DESC) until `limit` matches
        are found or the range is exhausted, so a rare old match is not
        lost to an arbitrary candidate window. Returns
        {"results": [...], "scanned": int, "truncated": bool}.
        """
        regex = re.compile(pattern, re.IGNORECASE)
        results: list[dict] = []
        scanned = 0
        last_id: int | None = None
        truncated = False
        page_size = 5000

        while len(results) < limit:
            query = "SELECT * FROM messages WHERE content IS NOT NULL"
            params: list[Any] = []
            if chat_id is not None:
                query += " AND chat_id = ?"
                params.append(chat_id)
            if sender is not None:
                query += " AND instr(py_casefold(sender_name), ?) > 0"
                params.append(sender.casefold())
            if hours is not None:
                cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
                query += " AND timestamp >= ?"
                params.append(cutoff)
            if last_id is not None:
                query += " AND id < ?"
                params.append(last_id)
            query += " ORDER BY id DESC LIMIT ?"
            params.append(page_size)

            rows = self.conn.execute(query, params).fetchall()
            if not rows:
                break
            for row in rows:
                scanned += 1
                if scanned > self.MAX_REGEX_SCAN:
                    truncated = True
                    break
                msg = dict(row)
                if regex.search(msg.get("content") or ""):
                    results.append(msg)
                    if len(results) >= limit:
                        break
            if truncated or len(results) >= limit:
                break
            last_id = rows[-1]["id"]

        return {"results": results, "scanned": scanned, "truncated": truncated}

    def get_recent(
        self,
        chat_id: int | None = None,
        sender: str | None = None,
        hours: int | None = 24,
        limit: int = 500,
    ) -> list[dict]:
        """Get the latest messages, returned in chronological order."""
        if hours is not None:
            cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
            base_query = "SELECT * FROM messages WHERE timestamp >= ?"
            params: list[Any] = [cutoff]
        else:
            base_query = "SELECT * FROM messages WHERE 1=1"
            params = []
        if chat_id is not None:
            base_query += " AND chat_id = ?"
            params.append(chat_id)
        if sender is not None:
            base_query += " AND sender_name LIKE ?"
            params.append(f"%{sender}%")
        query = (
            f"SELECT * FROM ({base_query} ORDER BY timestamp DESC LIMIT ?) ORDER BY timestamp ASC"
        )
        rows = self.conn.execute(query, params + [limit]).fetchall()
        return [dict(r) for r in rows]

    def iter_messages(self, chat_id: int | None = None, hours: int | None = None,
                      batch: int = 2000):
        """Stream messages chronologically via keyset pagination (#35) —
        full exports never load the whole chat into memory and never
        silently cap at an arbitrary limit."""
        last_ts, last_id = "", 0
        cutoff = None
        if hours is not None:
            cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        while True:
            query = "SELECT * FROM messages WHERE (timestamp, id) > (?, ?)"
            params: list[Any] = [last_ts, last_id]
            if chat_id is not None:
                query += " AND chat_id = ?"
                params.append(chat_id)
            if cutoff is not None:
                query += " AND timestamp >= ?"
                params.append(cutoff)
            query += " ORDER BY timestamp, id LIMIT ?"
            params.append(batch)
            rows = self.conn.execute(query, params).fetchall()
            if not rows:
                return
            for row in rows:
                yield dict(row)
            last_ts, last_id = rows[-1]["timestamp"], rows[-1]["id"]

    def get_today(
        self,
        chat_id: int | None = None,
        tz_offset_hours: int | None = None,
        limit: int = 5000,
    ) -> list[dict]:
        """Get today's messages (in local timezone).

        Args:
            tz_offset_hours: Local timezone offset from UTC.
                             If None, auto-detect from system timezone.
        """
        # Today 00:00 in local time → UTC
        now_utc = datetime.now(timezone.utc)
        if tz_offset_hours is not None:
            local_tz = timezone(timedelta(hours=tz_offset_hours))
        else:
            # Auto-detect system timezone
            local_tz = datetime.now().astimezone().tzinfo
        today_local = now_utc.astimezone(local_tz).replace(
            hour=0,
            minute=0,
            second=0,
            microsecond=0,
        )
        cutoff_utc = today_local.astimezone(timezone.utc).isoformat()

        query = "SELECT * FROM messages WHERE timestamp >= ?"
        params: list[Any] = [cutoff_utc]
        if chat_id is not None:
            query += " AND chat_id = ?"
            params.append(chat_id)
        query += " ORDER BY chat_name, timestamp ASC LIMIT ?"
        params.append(limit)
        rows = self.conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]

    def get_chats(self) -> list[dict]:
        """Get all known chats with message counts."""
        rows = self.conn.execute(
            """SELECT chat_id, chat_name, COUNT(*) as msg_count,
                      MIN(timestamp) as first_msg, MAX(timestamp) as last_msg
               FROM messages
               GROUP BY chat_id
               ORDER BY msg_count DESC"""
        ).fetchall()
        return [dict(r) for r in rows]

    def get_last_msg_id(self, chat_id: int) -> int | None:
        """Get the latest msg_id for a chat, used for incremental sync."""
        row = self.conn.execute(
            "SELECT MAX(msg_id) FROM messages WHERE chat_id = ?", (chat_id,)
        ).fetchone()
        return row[0] if row and row[0] is not None else None

    def count(self, chat_id: int | None = None) -> int:
        if chat_id is not None:
            row = self.conn.execute(
                "SELECT COUNT(*) FROM messages WHERE chat_id = ?", (chat_id,)
            ).fetchone()
        else:
            row = self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()
        return row[0]

    def get_latest_timestamp(self, chat_id: int | None = None) -> str | None:
        """Return the latest stored message timestamp for a chat or the whole DB."""
        if chat_id is not None:
            row = self.conn.execute(
                "SELECT MAX(timestamp) FROM messages WHERE chat_id = ?", (chat_id,)
            ).fetchone()
        else:
            row = self.conn.execute("SELECT MAX(timestamp) FROM messages").fetchone()
        return row[0] if row and row[0] is not None else None

    def delete_chat(self, chat_id: int) -> dict:
        """Cascade-delete an entire chat: messages, FTS, links, attachments,
        gap cursors. Returns per-table counts and attachment file paths (#24)."""
        with self.conn:
            file_rows = self.conn.execute(
                "SELECT local_path, text_path, transcript_path FROM attachments"
                " WHERE chat_id = ?",
                (chat_id,),
            ).fetchall()
            files = [p for r in file_rows for p in r if p]
            msgs = self.conn.execute(
                "DELETE FROM messages WHERE chat_id = ?", (chat_id,)
            ).rowcount
            atts = self.conn.execute(
                "DELETE FROM attachments WHERE chat_id = ?", (chat_id,)
            ).rowcount
            lnks = self.conn.execute(
                "DELETE FROM links WHERE chat_id = ?", (chat_id,)
            ).rowcount
            gaps = self.conn.execute(
                "DELETE FROM sync_gaps WHERE chat_id = ?", (chat_id,)
            ).rowcount
            # Forget the delta checkpoint too, or the next refresh would see
            # the chat as "unchanged" and never refill it.
            self.conn.execute("DELETE FROM chat_sync_state WHERE chat_id = ?", (chat_id,))
        return {
            "messages": msgs,
            "attachments": atts,
            "links": lnks,
            "gaps": gaps,
            "files": files,
        }

    def top_senders(
        self,
        chat_id: int | None = None,
        hours: int | None = None,
        limit: int = 20,
    ) -> list[dict]:
        """Get most active senders ranked by message count."""
        conditions = ["(sender_id IS NOT NULL OR sender_name IS NOT NULL)"]
        params: list[Any] = []
        if chat_id is not None:
            conditions.append("chat_id = ?")
            params.append(chat_id)
        if hours is not None:
            cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
            conditions.append("timestamp >= ?")
            params.append(cutoff)

        where = " AND ".join(conditions)
        rows = self.conn.execute(
            f"""SELECT MAX(sender_name) as sender_name, sender_id, COUNT(*) as msg_count,
                       MIN(timestamp) as first_msg, MAX(timestamp) as last_msg
                FROM messages WHERE {where}
                GROUP BY COALESCE(CAST(sender_id AS TEXT), 'name:' || COALESCE(sender_name, ''))
                ORDER BY msg_count DESC
                LIMIT ?""",
            params + [limit],
        ).fetchall()
        return [dict(r) for r in rows]

    def timeline(
        self,
        chat_id: int | None = None,
        hours: int | None = None,
        granularity: str = "day",
    ) -> list[dict]:
        """Get message count grouped by time period."""
        # Bucket by the user's local timezone, per-timestamp (DST-correct):
        # SQLite's 'localtime' modifier honours TZ for each conversion (#37).
        if granularity == "hour":
            time_expr = "strftime('%Y-%m-%dT%H', timestamp, 'localtime')"
        else:
            time_expr = "strftime('%Y-%m-%d', timestamp, 'localtime')"

        conditions = ["1=1"]
        params: list[Any] = []
        if chat_id is not None:
            conditions.append("chat_id = ?")
            params.append(chat_id)
        if hours is not None:
            cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
            conditions.append("timestamp >= ?")
            params.append(cutoff)

        where = " AND ".join(conditions)
        rows = self.conn.execute(
            f"""SELECT {time_expr} as period, COUNT(*) as msg_count
                FROM messages WHERE {where}
                GROUP BY period
                ORDER BY period ASC""",
            params,
        ).fetchall()
        return [dict(r) for r in rows]

    # ─────────────────── fork additions: brief / links / thread / style ───────────────────

    def brief(self, chat_id: int) -> dict:
        """Chat passport: volume, activity, top senders, attachments, links."""
        totals = self.conn.execute(
            "SELECT COUNT(*) AS total, MIN(timestamp) AS first_msg, MAX(timestamp) AS last_msg"
            " FROM messages WHERE chat_id = ?",
            (chat_id,),
        ).fetchone()

        def _count_since(days: int) -> int:
            cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
            return self.conn.execute(
                "SELECT COUNT(*) FROM messages WHERE chat_id = ? AND timestamp >= ?",
                (chat_id, cutoff),
            ).fetchone()[0]

        top_days = self.conn.execute(
            "SELECT strftime('%Y-%m-%d', timestamp, 'localtime') AS day, COUNT(*) AS msg_count"
            " FROM messages WHERE chat_id = ? GROUP BY day ORDER BY msg_count DESC LIMIT 3",
            (chat_id,),
        ).fetchall()
        attachments = self.conn.execute(
            "SELECT kind, COUNT(*) AS n FROM attachments WHERE chat_id = ? GROUP BY kind",
            (chat_id,),
        ).fetchall()
        links = self.conn.execute(
            "SELECT kind, COUNT(*) AS n FROM links WHERE chat_id = ? GROUP BY kind",
            (chat_id,),
        ).fetchall()
        return {
            "total": totals["total"],
            "first_msg": totals["first_msg"],
            "last_msg": totals["last_msg"],
            "msgs_7d": _count_since(7),
            "msgs_30d": _count_since(30),
            "top_days": [dict(r) for r in top_days],
            "top_senders": self.top_senders(chat_id=chat_id, limit=5),
            "attachments": {r["kind"]: r["n"] for r in attachments},
            "links": {r["kind"]: r["n"] for r in links},
        }

    def get_links(
        self,
        chat_id: int | None = None,
        hours: int | None = None,
        kind: str | None = None,
        limit: int = 100,
    ) -> list[dict]:
        """Shared links, newest first, with message context."""
        query = """SELECT l.chat_id, l.msg_id, l.url, l.fetch_url, l.kind,
                          m.timestamp, m.sender_name, m.chat_name,
                          substr(coalesce(m.content, ''), 1, 160) AS snippet
                   FROM links l
                   LEFT JOIN messages m ON m.chat_id = l.chat_id AND m.msg_id = l.msg_id
                   WHERE 1=1"""
        params: list[Any] = []
        if chat_id is not None:
            query += " AND l.chat_id = ?"
            params.append(chat_id)
        if kind is not None:
            query += " AND l.kind = ?"
            params.append(kind)
        if hours is not None:
            cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
            query += " AND m.timestamp >= ?"
            params.append(cutoff)
        query += " ORDER BY m.timestamp DESC LIMIT ?"
        params.append(limit)
        return [dict(r) for r in self.conn.execute(query, params).fetchall()]

    def get_attachments(
        self,
        chat_id: int | None = None,
        hours: int | None = None,
        kind: str | None = None,
        limit: int = 200,
        only_pending: bool = False,
    ) -> list[dict]:
        """Attachment metadata, newest first. only_pending → not yet downloaded."""
        query = """SELECT a.*, m.timestamp, m.sender_name, m.chat_name,
                          substr(coalesce(m.content, ''), 1, 120) AS snippet
                   FROM attachments a
                   LEFT JOIN messages m ON m.chat_id = a.chat_id AND m.msg_id = a.msg_id
                   WHERE 1=1"""
        params: list[Any] = []
        if chat_id is not None:
            query += " AND a.chat_id = ?"
            params.append(chat_id)
        if kind is not None:
            query += " AND a.kind = ?"
            params.append(kind)
        if hours is not None:
            cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
            query += " AND m.timestamp >= ?"
            params.append(cutoff)
        if only_pending:
            query += " AND a.local_path IS NULL"
        query += " ORDER BY m.timestamp DESC LIMIT ?"
        params.append(limit)
        return [dict(r) for r in self.conn.execute(query, params).fetchall()]

    def mark_attachment_downloaded(
        self,
        chat_id: int,
        msg_id: int,
        *,
        local_path: str,
        sha256: str,
        text_path: str | None = None,
        file_name: str | None = None,
    ) -> None:
        self.conn.execute(
            """UPDATE attachments
               SET local_path = ?, sha256 = ?, text_path = ?,
                   file_name = COALESCE(?, file_name),
                   downloaded_at = ?
               WHERE chat_id = ? AND msg_id = ?""",
            (
                local_path,
                sha256,
                text_path,
                file_name,
                datetime.now(timezone.utc).isoformat(),
                chat_id,
                msg_id,
            ),
        )
        self.conn.commit()

    def get_thread(self, chat_id: int, msg_id: int, max_hops: int = 200) -> list[dict]:
        """Reconstruct a reply thread: climb to the root, then collect all
        descendants, returned in chronological order."""
        root_id = msg_id
        for _ in range(max_hops):
            row = self.conn.execute(
                "SELECT reply_to_msg_id FROM messages WHERE chat_id = ? AND msg_id = ?",
                (chat_id, root_id),
            ).fetchone()
            parent = row["reply_to_msg_id"] if row else None
            if not parent:
                break
            # Follow even into a parent that was never synced (poll, service
            # message, out of sync window): it becomes a *virtual* root, so
            # sibling replies to it are still collected below.
            root_id = parent
            exists = self.conn.execute(
                "SELECT 1 FROM messages WHERE chat_id = ? AND msg_id = ?",
                (chat_id, parent),
            ).fetchone()
            if not exists:
                break  # cannot climb past a gap in the local cache

        rows = self.conn.execute(
            """WITH RECURSIVE thread(mid) AS (
                   VALUES(?)
                   UNION
                   SELECT m.msg_id FROM messages m
                   JOIN thread t ON m.reply_to_msg_id = t.mid
                   WHERE m.chat_id = ?
               )
               SELECT m.* FROM messages m
               JOIN thread t ON m.msg_id = t.mid
               WHERE m.chat_id = ?
               ORDER BY m.timestamp ASC""",
            (root_id, chat_id, chat_id),
        ).fetchall()
        return [dict(r) for r in rows]

    # ─────────────────── marked-ID migration (#21) ───────────────────

    def has_chat(self, chat_id: int) -> bool:
        return (
            self.conn.execute(
                "SELECT 1 FROM messages WHERE chat_id = ? LIMIT 1", (chat_id,)
            ).fetchone()
            is not None
        )

    def remap_chat_id(self, old_id: int, new_id: int) -> int:
        """Move all rows of a chat to a new key (legacy bare → marked ID).

        Rows whose (chat_id, msg_id) already exist under the new key are
        dropped as duplicates — nothing is merged across different peers,
        because the caller derives new_id from the resolved entity itself.
        Returns the number of migrated message rows.
        """
        moved = 0
        with self.conn:  # single transaction
            cur = self.conn.execute(
                "UPDATE OR IGNORE messages SET chat_id = ? WHERE chat_id = ?",
                (new_id, old_id),
            )
            moved = max(cur.rowcount, 0)
            for table in ("attachments", "links", "sync_gaps", "chat_sync_state"):
                self.conn.execute(
                    f"UPDATE OR IGNORE {table} SET chat_id = ? WHERE chat_id = ?",
                    (new_id, old_id),
                )
                self.conn.execute(f"DELETE FROM {table} WHERE chat_id = ?", (old_id,))
            # Leftover message rows are duplicates already present under new_id;
            # the FTS delete-trigger cleans their index entries.
            self.conn.execute("DELETE FROM messages WHERE chat_id = ?", (old_id,))
        return moved

    # ─────────────────── sync gap cursors (#22) ───────────────────

    def record_gap(self, chat_id: int, from_id: int, to_id: int, kind: str = "gap") -> bool:
        """Remember an unfetched message range (from_id, to_id), both exclusive.

        Returns True when a non-empty range was recorded.
        """
        if to_id - from_id <= 1:
            return False
        return self.record_gap_id(chat_id, from_id, to_id, kind) is not None

    def record_gap_id(
        self, chat_id: int, from_id: int, to_id: int, kind: str = "gap"
    ) -> int | None:
        """record_gap returning the row id (for live cursor updates)."""
        if to_id - from_id <= 1:
            return None
        cur = self.conn.execute(
            """INSERT OR IGNORE INTO sync_gaps (chat_id, from_id, to_id, kind, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (chat_id, from_id, to_id, kind, datetime.now(timezone.utc).isoformat()),
        )
        self.conn.commit()
        if cur.lastrowid and cur.rowcount > 0:
            return cur.lastrowid
        row = self.conn.execute(
            "SELECT id FROM sync_gaps WHERE chat_id=? AND from_id=? AND to_id=? AND kind=?",
            (chat_id, from_id, to_id, kind),
        ).fetchone()
        return row["id"] if row else None

    def get_gaps(self, chat_id: int | None = None, kind: str | None = None) -> list[dict]:
        query = "SELECT * FROM sync_gaps WHERE 1=1"
        params: list[Any] = []
        if chat_id is not None:
            query += " AND chat_id = ?"
            params.append(chat_id)
        if kind is not None:
            query += " AND kind = ?"
            params.append(kind)
        query += " ORDER BY chat_id, to_id DESC"
        return [dict(r) for r in self.conn.execute(query, params).fetchall()]

    def shrink_gap(self, gap_id: int, new_to_id: int) -> None:
        """Lower a gap's upper bound after a partial fill; delete when empty."""
        row = self.conn.execute(
            "SELECT from_id FROM sync_gaps WHERE id = ?", (gap_id,)
        ).fetchone()
        if row is None:
            return
        if new_to_id - row["from_id"] <= 1:
            self.conn.execute("DELETE FROM sync_gaps WHERE id = ?", (gap_id,))
        else:
            self.conn.execute(
                "UPDATE sync_gaps SET to_id = ? WHERE id = ?", (new_to_id, gap_id)
            )
        self.conn.commit()

    def delete_gap(self, gap_id: int) -> None:
        self.conn.execute("DELETE FROM sync_gaps WHERE id = ?", (gap_id,))
        self.conn.commit()

    def chats_with_gaps(self, kind: str = "gap") -> set[int]:
        rows = self.conn.execute(
            "SELECT DISTINCT chat_id FROM sync_gaps WHERE kind = ?", (kind,)
        ).fetchall()
        return {r[0] for r in rows}

    # ─────────────────── delta refresh checkpoints ───────────────────

    def get_last_msg_ids(self) -> dict[int, int]:
        """MAX(msg_id) per chat in one covering-index scan."""
        rows = self.conn.execute(
            "SELECT chat_id, MAX(msg_id) FROM messages"
            " WHERE platform = 'telegram' GROUP BY chat_id"
        ).fetchall()
        return {r[0]: r[1] for r in rows}

    def get_chat_sync_states(self) -> dict[int, dict]:
        rows = self.conn.execute("SELECT * FROM chat_sync_state").fetchall()
        return {r["chat_id"]: dict(r) for r in rows}

    def mark_chats_seen(self, rows: list[tuple[int, str | None, int, bool]]) -> None:
        """Record enumerated dialogs: (chat_id, name, top_id, up_to_date).

        up_to_date means the index already holds everything up to top_id,
        so the checkpoint advances without a fetch (first delta pass after
        an upgrade, chats whose top message is a skipped service message).
        """
        now = datetime.now(timezone.utc).isoformat()
        with self.conn:
            self.conn.executemany(
                """INSERT INTO chat_sync_state
                       (chat_id, chat_name, seen_top_id, synced_top_id, seen_at, synced_at)
                   VALUES (?1, ?2, ?3, CASE WHEN ?4 THEN ?3 ELSE 0 END, ?5,
                           CASE WHEN ?4 THEN ?5 END)
                   ON CONFLICT(chat_id) DO UPDATE SET
                       chat_name = coalesce(excluded.chat_name, chat_name),
                       seen_top_id = excluded.seen_top_id,
                       seen_at = excluded.seen_at,
                       synced_top_id = CASE WHEN ?4
                           THEN max(synced_top_id, excluded.seen_top_id)
                           ELSE synced_top_id END,
                       synced_at = CASE WHEN ?4 THEN excluded.seen_at ELSE synced_at END""",
                [(cid, name, top, 1 if ok else 0, now) for cid, name, top, ok in rows],
            )

    def mark_chat_synced(self, chat_id: int, chat_name: str | None, top_id: int) -> None:
        """A sync covered everything up to top_id for this chat."""
        now = datetime.now(timezone.utc).isoformat()
        with self.conn:
            self.conn.execute(
                """INSERT INTO chat_sync_state
                       (chat_id, chat_name, seen_top_id, synced_top_id, seen_at, synced_at)
                   VALUES (?1, ?2, ?3, ?3, ?4, ?4)
                   ON CONFLICT(chat_id) DO UPDATE SET
                       chat_name = coalesce(excluded.chat_name, chat_name),
                       synced_top_id = max(synced_top_id, excluded.synced_top_id),
                       seen_top_id = max(seen_top_id, excluded.synced_top_id),
                       synced_at = excluded.synced_at""",
                (chat_id, chat_name, top_id, now),
            )

    def forget_chat_states(self, chat_ids) -> None:
        ids = [(cid,) for cid in chat_ids]
        if ids:
            with self.conn:
                self.conn.executemany("DELETE FROM chat_sync_state WHERE chat_id = ?", ids)

    def get_meta(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM sync_meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, key: str, value: str | None) -> None:
        with self.conn:
            if value is None:
                self.conn.execute("DELETE FROM sync_meta WHERE key = ?", (key,))
            else:
                self.conn.execute(
                    "INSERT INTO sync_meta (key, value) VALUES (?, ?)"
                    " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, value),
                )

    def count_gaps(self, kind: str = "gap", chat_id: int | None = None) -> int:
        query = "SELECT COUNT(*) FROM sync_gaps WHERE kind = ?"
        params: list[Any] = [kind]
        if chat_id is not None:
            query += " AND chat_id = ?"
            params.append(chat_id)
        return self.conn.execute(query, params).fetchone()[0]

    def get_style_corpus(
        self,
        sender_id: int,
        chat_id: int | None = None,
        limit: int = 500,
        min_len: int = 15,
    ) -> list[dict]:
        """My own messages, newest first — the corpus for style calibration."""
        query = (
            "SELECT content, chat_name, timestamp FROM messages"
            " WHERE sender_id = ? AND content IS NOT NULL"
            " AND length(content) >= ? AND content NOT LIKE '/%'"
        )
        params: list[Any] = [sender_id, min_len]
        if chat_id is not None:
            query += " AND chat_id = ?"
            params.append(chat_id)
        query += " ORDER BY timestamp DESC LIMIT ?"
        params.append(limit)
        return [dict(r) for r in self.conn.execute(query, params).fetchall()]

    def close(self):
        self.conn.close()
