"""Telegram client with connection reuse and entity caching."""

from __future__ import annotations

import asyncio
import json
import logging
import random
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from telethon import TelegramClient, events
from telethon.errors import FloodWaitError
from telethon.tl.tlobject import TLObject
from telethon.tl.types import Channel, Chat, User

from .config import (
    get_api_credentials,
    get_session_path,
    is_default_api_id,
)
from .console import console
from .db import MessageDB
from .extract import extract_message_meta
from .sessionlock import session_lock

log = logging.getLogger(__name__)

# Telegram Desktop 5.x fingerprint — makes the session look like a real client
_DEVICE_MODEL = "Desktop"
_SYSTEM_VERSION = "macOS 15.3"
_APP_VERSION = "5.12.1"
_LANG_CODE = "en"
_SYSTEM_LANG_CODE = "en-US"

# Progressive sync: limit for first-time chat sync (no prior messages in DB)
_FIRST_SYNC_LIMIT = 500


def remove_local_files(paths: list[str]) -> None:
    """Best-effort removal of downloaded attachment files (privacy, #24)."""
    from pathlib import Path

    for raw in paths:
        try:
            Path(raw).unlink(missing_ok=True)
        except OSError as e:
            log.warning("could not remove %s: %s", raw, e)


def marked_peer_id(entity) -> int:
    """Collision-free chat key: Telethon's marked ID (#21).

    User/basic group/channel bare IDs share one numeric space; the marked
    form (user 123 / group -123 / channel -100123…) is unambiguous. Falls
    back to .id for non-TL objects (test fakes).
    """
    try:
        from telethon import utils

        return utils.get_peer_id(entity)
    except Exception:
        return getattr(entity, "id", 0)


def _remap_legacy_chat_id(db: MessageDB, entity, marked: int) -> None:
    """Move rows stored under the legacy bare ID to the marked ID, once."""
    bare = getattr(entity, "id", None)
    if not bare or bare == marked:
        return
    if db.has_chat(bare):
        moved = db.remap_chat_id(bare, marked)
        log.info("migrated chat %s -> %s (%d rows)", bare, marked, moved)


def _get_sender_name(sender: User | Channel | Chat | None) -> str | None:
    if sender is None:
        return None
    if isinstance(sender, User):
        parts = [sender.first_name or "", sender.last_name or ""]
        name = " ".join(p for p in parts if p)
        return name or sender.username or str(sender.id)
    return getattr(sender, "title", None) or str(sender.id)


_default_api_warned = False


@asynccontextmanager
async def connect(wait: float | None = None) -> AsyncGenerator[TelegramClient, None]:
    """Async context manager for Telegram client — single connection, reuse within scope.

    Holds the cross-process session lock for the whole scope (see
    sessionlock): interactive callers wait for it (wait=None → default,
    asking background workers to yield); background workers pass wait=0
    and get SessionBusyError instead of queueing.
    """
    def _on_wait() -> None:
        console.print(
            "[dim]Telegram session is busy (background sync) — "
            "asked it to yield, waiting…[/dim]"
        )

    with session_lock(wait, on_wait=_on_wait):
        async with _connect_unlocked() as client:
            yield client


@asynccontextmanager
async def _connect_unlocked() -> AsyncGenerator[TelegramClient, None]:
    global _default_api_warned
    api_id, api_hash = get_api_credentials()

    if not _default_api_warned and is_default_api_id():
        _default_api_warned = True
        console.print(
            "[dim]Using built-in Telegram Desktop API keys (api_id 2040). "
            "Fine for regular use; for heavy syncing get your own at "
            "https://my.telegram.org and rerun tg setup.[/dim]"
        )

    c = TelegramClient(
        get_session_path(),
        api_id,
        api_hash,
        device_model=_DEVICE_MODEL,
        system_version=_SYSTEM_VERSION,
        app_version=_APP_VERSION,
        lang_code=_LANG_CODE,
        system_lang_code=_SYSTEM_LANG_CODE,
    )
    await c.start()
    _harden_session_files()
    await _cache_me(c)
    try:
        yield c
    finally:
        await c.disconnect()


def _harden_session_files() -> None:
    """Session file = full account access; keep it 0600 (#28)."""
    from pathlib import Path

    from .config import harden_path

    base = Path(get_session_path())
    for suffix in (".session", ".session-journal"):
        harden_path(base.with_suffix(suffix))


async def check_auth(wait: float | None = None) -> dict:
    """Non-interactive authentication probe for `tg status` (#32).

    Connects WITHOUT Telethon's start() so a missing session can never
    prompt for phone/code — safe for installers and agents. Distinguishes
    "not authorized" from "network unreachable". When another tg process
    holds the session past `wait`, reports busy=True with the cached
    identity instead of a misleading "database is locked".
    """
    from .sessionlock import SessionBusyError

    try:
        with session_lock(wait):
            return await _check_auth_unlocked()
    except SessionBusyError as e:
        me = load_cached_me()
        info = {
            "authenticated": me is not None,
            "reachable": True,
            "busy": True,
            "error": None if me else str(e),
        }
        if me:
            first, _, last = (me.get("name") or "").partition(" ")
            info.update(
                id=me.get("id"),
                first_name=first,
                last_name=last,
                username=me.get("username") or "",
                phone="",
            )
        return info


async def _check_auth_unlocked() -> dict:
    try:
        api_id, api_hash = get_api_credentials()
    except RuntimeError as e:
        # Not a network problem — callers must not suggest retrying.
        return {
            "authenticated": False,
            "reachable": False,
            "config_error": True,
            "error": str(e),
        }
    c = TelegramClient(
        get_session_path(),
        api_id,
        api_hash,
        device_model=_DEVICE_MODEL,
        system_version=_SYSTEM_VERSION,
        app_version=_APP_VERSION,
        lang_code=_LANG_CODE,
        system_lang_code=_SYSTEM_LANG_CODE,
    )
    try:
        await c.connect()
    except Exception as e:
        return {"authenticated": False, "reachable": False, "error": str(e)}
    try:
        if not await c.is_user_authorized():
            return {"authenticated": False, "reachable": True, "error": None}
        me = await c.get_me()
        await _cache_me(c)
        return {
            "authenticated": True,
            "reachable": True,
            "error": None,
            "id": me.id,
            "first_name": me.first_name or "",
            "last_name": me.last_name or "",
            "username": me.username or "",
            "phone": me.phone or "",
        }
    except Exception as e:
        return {"authenticated": False, "reachable": True, "error": str(e)}
    finally:
        await c.disconnect()


async def _cache_me(client: TelegramClient) -> None:
    """Best-effort cache of the account identity so offline commands
    (e.g. `tg style`) know the user's sender_id without connecting."""
    try:
        import json

        from .config import get_data_dir

        me = await client.get_me()
        if me is None:
            return
        payload = {
            "id": me.id,
            "username": me.username,
            "name": _get_sender_name(me),
        }
        me_path = get_data_dir() / "me.json"
        me_path.write_text(json.dumps(payload, ensure_ascii=False))
        from .config import harden_path

        harden_path(me_path)
    except Exception as e:  # pragma: no cover - never break a real command
        log.debug("me.json cache failed: %s", e)


def load_cached_me() -> dict | None:
    """Read the cached account identity, or None when never connected."""
    import json

    from .config import get_data_dir

    path = get_data_dir() / "me.json"
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


async def list_chats(
    client: TelegramClient,
    chat_type: str | None = None,
) -> list[dict]:
    """List all dialogs (chats/groups/channels) the user has joined."""
    results = []
    async for dialog in client.iter_dialogs():
        entity = dialog.entity
        t = "unknown"
        if isinstance(entity, User):
            t = "user"
        elif isinstance(entity, Chat):
            t = "group"
        elif isinstance(entity, Channel):
            t = "channel" if entity.broadcast else "supergroup"

        if chat_type and t != chat_type:
            continue

        results.append(
            {
                "id": dialog.id,
                "name": dialog.name,
                "type": t,
                "unread": dialog.unread_count,
            }
        )
    return results


async def get_chat_info(client: TelegramClient, chat: str | int) -> dict | None:
    """Get detailed information about a chat."""
    try:
        entity = await client.get_entity(chat)
    except Exception as e:
        log.debug("get_chat_info failed for %s: %s", chat, e)
        return None

    info: dict[str, str] = {}
    info["Title"] = getattr(entity, "title", None) or getattr(entity, "first_name", "") or str(chat)
    info["ID"] = str(entity.id)

    if isinstance(entity, User):
        info["Type"] = "User"
        info["Username"] = f"@{entity.username}" if entity.username else "—"
        info["Phone"] = entity.phone or "—"
    elif isinstance(entity, Chat):
        info["Type"] = "Group"
        info["Members"] = str(getattr(entity, "participants_count", "?"))
    elif isinstance(entity, Channel):
        info["Type"] = "Channel" if entity.broadcast else "Supergroup"
        info["Username"] = f"@{entity.username}" if entity.username else "—"
        try:
            from telethon.tl.functions.channels import GetFullChannelRequest

            full = await client(GetFullChannelRequest(entity))
            info["Members"] = str(full.full_chat.participants_count or "?")
            if full.full_chat.about:
                info["Description"] = full.full_chat.about[:200]
        except Exception as e:
            info["Members"] = "?"
            log.debug("Failed to get full channel info: %s", e)

    return info


class _Ingest:
    """Shared message-processing pipeline for history fetches and gap fills.

    Batches are committed as iteration goes, so everything processed before
    an interruption is already durable — the caller only needs to record the
    unfetched remainder as a gap cursor.
    """

    BATCH_SIZE = 200

    def __init__(self, db: MessageDB, chat_id: int, chat_name: str):
        self.db = db
        self.chat_id = chat_id
        self.chat_name = chat_name
        self.sender_cache: dict[int, str] = {}
        self.batch: list[dict] = []
        self.att_batch: list[dict] = []
        self.link_batch: list[dict] = []
        self.stored = 0
        self.seen = 0
        self.oldest_seen: int | None = None

    def add(self, msg) -> bool:
        """Process one message; returns True when a batch was flushed."""
        self.seen += 1
        self.oldest_seen = msg.id  # newest-first iteration: last seen = oldest

        meta = extract_message_meta(msg)
        # Media-only messages (a file without caption) must be kept;
        # service messages (no text, no media) are skipped.
        if msg.text is None and msg.message is None and not meta["has_media"]:
            return False

        sender_name = None
        if msg.sender_id:
            if msg.sender_id in self.sender_cache:
                sender_name = self.sender_cache[msg.sender_id]
            else:
                # Telethon caches sender in msg._sender from the response
                cached = getattr(msg, "_sender", None) or getattr(msg, "sender", None)
                if cached:
                    sender_name = _get_sender_name(cached)
                if sender_name:
                    self.sender_cache[msg.sender_id] = sender_name

        content = msg.text or msg.message or ""
        ts = msg.date
        if ts and ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)

        self.batch.append(
            dict(
                chat_id=self.chat_id,
                chat_name=self.chat_name,
                msg_id=msg.id,
                sender_id=msg.sender_id,
                sender_name=sender_name,
                content=content,
                timestamp=ts or datetime.now(timezone.utc),
                reply_to_msg_id=meta["reply_to_msg_id"],
                has_media=meta["has_media"],
            )
        )
        if meta["attachment"]:
            self.att_batch.append(dict(chat_id=self.chat_id, msg_id=msg.id, **meta["attachment"]))
        for link in meta["links"]:
            self.link_batch.append(dict(chat_id=self.chat_id, msg_id=msg.id, **link))

        if len(self.batch) >= self.BATCH_SIZE:
            self.flush()
            return True
        return False

    def flush(self) -> None:
        # One transaction for messages + attachments + links (#23); edited
        # messages refresh their text, FTS entry and links (#24).
        self.stored += self.db.store_batch(self.batch, self.att_batch, self.link_batch)
        self.batch.clear()
        self.att_batch.clear()
        self.link_batch.clear()


async def _ingest_range(
    client: TelegramClient,
    entity,
    ingest: _Ingest,
    *,
    limit: int,
    min_id: int = 0,
    max_id: int = 0,
    on_progress: Callable[[int], None] | None = None,
    on_flush: Callable[[int], None] | None = None,
    batch_delay: float = 0,
) -> str | None:
    """Run one newest-first pass over a message range. Returns an error string
    (FloodWait included) or None; everything fetched so far is committed.
    on_flush(oldest_seen) fires after every committed batch so callers can
    keep a durable cursor — this survives even a hard kill (#22)."""
    try:
        async for msg in client.iter_messages(entity, limit=limit, min_id=min_id, max_id=max_id):
            flushed = ingest.add(msg)
            if flushed:
                if on_flush and ingest.oldest_seen is not None:
                    on_flush(ingest.oldest_seen)
                if on_progress:
                    on_progress(ingest.stored)
                # Anti-ban: throttle between pagination batches
                if batch_delay > 0:
                    jitter = batch_delay * random.uniform(-0.3, 0.3)
                    await asyncio.sleep(batch_delay + jitter)
        return None
    except FloodWaitError as e:
        console.print(f"[yellow]⚠ Telegram rate limit hit, waiting {e.seconds}s...[/yellow]")
        await asyncio.sleep(e.seconds + random.uniform(1, 3))
        return f"flood_wait:{e.seconds}"
    except Exception as e:
        log.warning("history fetch interrupted for %s: %s", ingest.chat_name, e)
        return str(e)
    finally:
        ingest.flush()


async def _resolve_peer(client: TelegramClient, chat):
    """Entity for `chat` — without a network round-trip when the caller
    already holds a resolved peer (dialog entity / cached InputPeer).

    client.get_entity() on an entity object still issues GetUsers/
    GetChannels per call; across thousands of dialogs that doubled the
    request count of every refresh pass."""
    if isinstance(chat, TLObject):
        return chat
    return await client.get_entity(chat)


def _peer_name(entity, fallback) -> str:
    return (
        getattr(entity, "title", None)
        or getattr(entity, "first_name", None)
        or str(fallback)
    )


async def fetch_history(
    client: TelegramClient,
    chat: str | int,
    limit: int = 1000,
    db: MessageDB | None = None,
    on_progress: Callable[[int], None] | None = None,
    min_id: int = 0,
    batch_delay: float = 0,
    *,
    chat_id: int | None = None,
    chat_name: str | None = None,
) -> dict:
    """Fetch history newest-first and store it, gap-safely.

    When the pass cannot cover the whole (min_id, newest] range — the limit
    was hit, or an error/FloodWait interrupted iteration — the unfetched
    remainder is recorded in sync_gaps so a later pass can heal it. A capped
    *first* sync (min_id=0) records a 'backfill' cursor instead: older
    history is reachable via `tg backfill`, but is not an integrity hole.

    Returns {"stored", "seen", "status": complete|partial|failed, "error"}.
    """
    owns_db = db is None
    if db is None:
        db = MessageDB()

    try:
        try:
            entity = await _resolve_peer(client, chat)
        except Exception as e:
            return {"stored": 0, "seen": 0, "status": "failed", "error": str(e)}
        chat_name = chat_name or _peer_name(entity, chat)
        if chat_id is None:
            chat_id = marked_peer_id(entity)
        _remap_legacy_chat_id(db, entity, chat_id)

        ingest = _Ingest(db, chat_id, chat_name)
        gap_kind = "backfill" if min_id == 0 else "gap"
        cursor_id: int | None = None

        def _on_flush(oldest: int) -> None:
            # Durable cursor: after every committed batch the unfetched
            # remainder (min_id, oldest) is on disk — a hard kill between
            # batches can no longer create a silent hole (#22).
            nonlocal cursor_id
            if cursor_id is None:
                cursor_id = db.record_gap_id(chat_id, min_id, oldest, kind=gap_kind)
            else:
                db.shrink_gap(cursor_id, oldest)

        error = await _ingest_range(
            client,
            entity,
            ingest,
            limit=limit,
            min_id=min_id,
            on_progress=on_progress,
            on_flush=_on_flush,
            batch_delay=batch_delay,
        )

        complete = error is None and ingest.seen < limit
        if cursor_id is not None:
            if complete:
                db.delete_gap(cursor_id)
            elif ingest.oldest_seen is not None:
                db.shrink_gap(cursor_id, ingest.oldest_seen)
        elif not complete and ingest.oldest_seen is not None:
            db.record_gap(chat_id, min_id, ingest.oldest_seen, kind=gap_kind)

        if complete:
            status = "complete"
        elif error is not None:
            status = "failed" if not error.startswith("flood_wait") else "partial"
        else:
            # Capped pass: an integrity gap means partial; a capped *first*
            # sync is by-design depth (backfill cursor), still complete.
            status = "partial" if gap_kind == "gap" else "complete"

        return {"stored": ingest.stored, "seen": ingest.seen, "status": status, "error": error}
    finally:
        if owns_db:
            db.close()


async def fill_gaps(
    client: TelegramClient,
    db: MessageDB,
    chat: str | int,
    *,
    kind: str = "gap",
    limit: int = 2000,
    batch_delay: float = 0,
    chat_id: int | None = None,
    chat_name: str | None = None,
) -> dict:
    """Heal recorded gap/backfill cursors for one chat.

    Each cursor is consumed newest-first inside its (from_id, to_id) window;
    a partial fill shrinks the cursor so no progress is ever lost.

    Returns {"stored", "closed", "remaining", "error"}.
    """
    try:
        entity = await _resolve_peer(client, chat)
    except Exception as e:
        return {"stored": 0, "closed": 0, "remaining": -1, "error": str(e)}
    if chat_id is None:
        chat_id = marked_peer_id(entity)
    _remap_legacy_chat_id(db, entity, chat_id)
    chat_name = chat_name or _peer_name(entity, chat)

    stored = 0
    closed = 0
    error = None
    for gap in db.get_gaps(chat_id=chat_id, kind=kind):
        ingest = _Ingest(db, chat_id, chat_name)
        error = await _ingest_range(
            client,
            entity,
            ingest,
            limit=limit,
            min_id=gap["from_id"],
            max_id=gap["to_id"],
            on_flush=lambda oldest, gap_id=gap["id"]: db.shrink_gap(gap_id, oldest),
            batch_delay=batch_delay,
        )
        stored += ingest.stored
        if error is None and ingest.seen < limit:
            db.delete_gap(gap["id"])  # window exhausted — gap closed
            closed += 1
        elif ingest.oldest_seen is not None:
            db.shrink_gap(gap["id"], ingest.oldest_seen)
        if error is not None:
            break
    return {
        "stored": stored,
        "closed": closed,
        "remaining": db.count_gaps(kind=kind, chat_id=chat_id),
        "error": error,
    }


_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def safe_attachment_filename(
    msg_id: int,
    raw_name: str | None,
    kind: str,
    mime_type: str | None,
) -> str:
    """Build a filesystem-safe name for a server-supplied attachment name.

    Telegram file names are attacker-controlled: they may contain path
    separators, `..`, absolute paths, control characters or Windows
    reserved names. The result is always a plain basename.
    """
    import mimetypes
    import re

    name = (raw_name or "").replace("\\", "/").split("/")[-1]
    name = re.sub(r'[<>:"|?*\x00-\x1f]', "_", name).strip().lstrip(".")
    stem = name.split(".")[0].upper()
    if not name or stem in _WINDOWS_RESERVED:
        ext = mimetypes.guess_extension(mime_type or "") or ""
        name = f"{kind}_{msg_id}{ext}"
    return f"{msg_id}_{name}"[:200]


async def download_attachments(
    client: TelegramClient,
    db: MessageDB,
    chat: str | int,
    *,
    msg_ids: list[int] | None = None,
    kinds: list[str] | None = None,
    hours: int | None = None,
    limit: int = 20,
    max_bytes: int = 100 * 1024 * 1024,
) -> list[dict]:
    """Download pending attachments for a chat and extract text where possible.

    Files land in <data_dir>/files/<chat_id>/, named <msg_id>_<file_name>.
    Extracted text goes next to the file as <name>.txt. Already-downloaded
    attachments (local_path set and the file still exists) are skipped, so
    re-running never duplicates work.
    """
    import hashlib
    from pathlib import Path

    from .config import get_data_dir
    from .textextract import extract_text, extractable

    entity = await client.get_entity(chat)
    chat_id = marked_peer_id(entity)
    _remap_legacy_chat_id(db, entity, chat_id)

    rows = db.get_attachments(chat_id=chat_id, hours=hours, limit=max(limit * 5, limit))
    targets = []
    rejected: list[dict] = []
    for row in rows:
        if msg_ids and row["msg_id"] not in msg_ids:
            continue
        if kinds and row["kind"] not in kinds:
            continue
        if row["local_path"] and Path(row["local_path"]).exists():
            continue
        if row["size_bytes"] and row["size_bytes"] > max_bytes:
            # Budget check happens BEFORE any bytes are transferred (#30).
            rejected.append(
                {
                    "msg_id": row["msg_id"],
                    "kind": row["kind"],
                    "status": "rejected",
                    "reason": f"size {row['size_bytes']} > limit {max_bytes}",
                }
            )
            continue
        targets.append(row)
        if len(targets) >= limit:
            break
    if not targets:
        return rejected

    files_dir = get_data_dir() / "files" / str(chat_id)
    files_dir.mkdir(parents=True, exist_ok=True)

    results: list[dict] = []
    by_id = {t["msg_id"]: t for t in targets}
    ids = list(by_id)
    for chunk_start in range(0, len(ids), 100):
        chunk = ids[chunk_start : chunk_start + 100]
        messages = await client.get_messages(entity, ids=chunk)
        for msg in messages or []:
            if msg is None or getattr(msg, "media", None) is None:
                continue
            row = by_id.get(msg.id)
            if row is None:
                continue
            name = safe_attachment_filename(
                msg.id, row["file_name"], row["kind"], row["mime_type"]
            )
            target = files_dir / name
            # Belt and braces: never write outside this chat's directory,
            # never silently overwrite an existing file.
            if not target.resolve().is_relative_to(files_dir.resolve()):
                log.warning("attachment path escapes files dir, skipping: %r", name)
                continue
            stem, dot, ext = name.partition(".")
            counter = 1
            while target.exists():
                target = files_dir / f"{stem}~{counter}{dot}{ext}"
                counter += 1
            try:
                saved = await client.download_media(msg, file=str(target))
            except FloodWaitError as e:
                console.print(f"[yellow]⚠ rate limit, waiting {e.seconds}s...[/yellow]")
                await asyncio.sleep(e.seconds + random.uniform(1, 3))
                target.unlink(missing_ok=True)  # drop the partial file (#30)
                continue
            except Exception as e:
                log.warning("download failed for msg %s: %s", msg.id, e)
                target.unlink(missing_ok=True)
                results.append(
                    {"msg_id": msg.id, "kind": row["kind"], "status": "failed",
                     "reason": str(e)}
                )
                continue
            if not saved:
                continue
            saved_path = Path(saved)
            from .config import harden_path

            harden_path(saved_path)
            # Streaming hash — a large video must not be read into RAM (#30).
            hasher = hashlib.sha256()
            with open(saved_path, "rb") as fh:
                for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                    hasher.update(chunk)
            sha = hasher.hexdigest()
            text_path = None
            extract_status = None
            if extractable(saved_path):
                from .textextract import ExtractionRejected

                try:
                    text = extract_text(saved_path)
                except ExtractionRejected as e:
                    extract_status = f"extraction rejected: {e}"
                    text = None
                if text:
                    tp = saved_path.with_name(saved_path.name + ".txt")
                    tp.write_text(text, encoding="utf-8")
                    harden_path(tp)
                    text_path = str(tp)
            db.mark_attachment_downloaded(
                chat_id,
                msg.id,
                local_path=str(saved_path),
                sha256=sha,
                text_path=text_path,
                file_name=saved_path.name,
            )
            entry = {
                "msg_id": msg.id,
                "kind": row["kind"],
                "status": "downloaded",
                "local_path": str(saved_path),
                "text_path": text_path,
                "sha256": sha,
            }
            if extract_status:
                entry["note"] = extract_status
            results.append(entry)
    return results + rejected


# Delta refresh tuning. A dialog whose top message predates the previous
# scan (minus a clock-skew margin) cannot hold anything that scan missed;
# GetDialogs returns dialogs newest-first, so enumeration stops there.
_DELTA_MARGIN = timedelta(minutes=10)
# Safety net: re-enumerate every dialog this often even in delta mode.
FULL_SCAN_INTERVAL = timedelta(hours=6)

_META_LAST_SCAN = "last_scan_started_at"
_META_LAST_FULL_SCAN = "last_full_scan_at"
_META_FORCE_FULL = "force_full_scan"
META_LAST_PASS = "last_pass"


def _dialog_top_id(dialog) -> int | None:
    raw = getattr(dialog, "dialog", None)
    top = getattr(raw, "top_message", None)
    if isinstance(top, int):
        return top
    msg = getattr(dialog, "message", None)
    msg_id = getattr(msg, "id", None)
    return msg_id if isinstance(msg_id, int) else None


def _dialog_date(dialog) -> datetime | None:
    date = getattr(dialog, "date", None)
    if not isinstance(date, datetime):
        return None
    return date if date.tzinfo else date.replace(tzinfo=timezone.utc)


def _parse_ts(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        ts = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


async def sync_all(
    client: TelegramClient,
    db: MessageDB,
    limit_per_chat: int = 5000,
    on_chat_done: Callable[[str, int, int], None] | None = None,
    delay: float = 1.0,
    max_chats: int | None = None,
    *,
    full: bool = False,
    should_yield: Callable[[], bool] | None = None,
) -> dict:
    """Refresh the index from Telegram — by default only chats that changed.

    Delta algorithm (one connection, cheap by construction):

    1. Enumerate dialogs newest-first. Each dialog carries its top message
       id; a chat is *dirty* when that id is beyond what the index already
       covers (chat_sync_state / stored messages), when it has open
       integrity gaps, or when an earlier pass saw it change but did not
       finish it. Clean chats cost nothing — no history request, no delay.
    2. Stop enumerating at the first non-pinned dialog older than the
       previous scan (minus a margin): everything after it is older still.
       Every FULL_SCAN_INTERVAL (or with full=True) the whole list is
       enumerated as a safety net.
    3. Fetch only dirty chats; chats left pending by earlier passes but not
       reached by this enumeration are resolved from the session's entity
       cache (no extra request).

    full=True additionally fetches *every* dialog (the pre-delta behaviour).
    should_yield is polled between chats; when it returns True the pass
    stops early (background workers yield the session to interactive
    commands) and the rest stays pending for the next pass.

    Returns a pass report; "results" is keyed by chat_id (fetched chats):
        {
          "enumerated": bool,     # dialog listing itself succeeded
          "error": str | None,    # enumeration error when not enumerated
          "mode": "delta" | "full-scan" | "full",
          "scanned": int,         # dialogs examined during enumeration
          "unchanged": int,       # clean dialogs skipped (counted in "ok")
          "synced": int,          # chats whose history was fetched
          "deferred": int,        # dirty chats left for the next pass
          "yielded": bool,        # stopped early via should_yield
          "total": int, "ok": int, "partial": int, "failed": int,
          "new_messages": int,
          "results": {chat_id: {"name", "new", "status", "error"}},
        }
    A pass proves nothing when "enumerated" is False, "failed" > 0 or
    "deferred" > 0 — callers (bootstrap) must not treat it as complete.
    """
    started = datetime.now(timezone.utc)
    last_scan = _parse_ts(db.get_meta(_META_LAST_SCAN))
    last_full = _parse_ts(db.get_meta(_META_LAST_FULL_SCAN))
    full_scan = (
        full
        or last_scan is None
        or last_full is None
        or started - last_full > FULL_SCAN_INTERVAL
        or db.get_meta(_META_FORCE_FULL) is not None
    )
    report: dict = {
        "enumerated": False,
        "error": None,
        "mode": "full" if full else ("full-scan" if full_scan else "delta"),
        "scanned": 0,
        "unchanged": 0,
        "synced": 0,
        "deferred": 0,
        "yielded": False,
        "total": 0,
        "ok": 0,
        "partial": 0,
        "failed": 0,
        "new_messages": 0,
        "results": {},
    }

    states = db.get_chat_sync_states()
    last_ids = db.get_last_msg_ids()
    gap_chats = db.chats_with_gaps(kind="gap")
    pending = {
        cid for cid, st in states.items() if st["seen_top_id"] > st["synced_top_id"]
    } | gap_chats
    stop_before = None if full_scan else last_scan - _DELTA_MARGIN

    # (chat_id, entity, name, top_id)
    work: list[tuple[int, object, str, int | None]] = []
    seen_rows: list[tuple[int, str | None, int, bool]] = []
    seen_ids: set[int] = set()
    stopped_early = False
    yielded_in_scan = False
    try:
        async for dialog in client.iter_dialogs():
            # A full enumeration is ~40 GetDialogs pages on a big account;
            # hand the session over mid-scan too, not only between chats.
            if should_yield is not None and should_yield():
                yielded_in_scan = True
                break
            entity = dialog.entity
            chat_id = marked_peer_id(entity)
            if chat_id in seen_ids:
                continue
            seen_ids.add(chat_id)
            name = dialog.name or (states.get(chat_id) or {}).get("chat_name") or str(chat_id)
            top = _dialog_top_id(dialog)
            covered = max(
                (states.get(chat_id) or {}).get("synced_top_id", 0),
                last_ids.get(chat_id, 0),
            )
            dirty = full or top is None or top > covered or chat_id in pending
            if top is not None:
                seen_rows.append((chat_id, name, top, not dirty))
            if dirty:
                work.append((chat_id, entity, name, top))
            else:
                report["unchanged"] += 1
            report["scanned"] += 1

            date = _dialog_date(dialog)
            if (
                stop_before is not None
                and date is not None
                and not getattr(dialog, "pinned", False)
                and date < stop_before
            ):
                stopped_early = True
                break
    except Exception as e:
        # A failed enumeration must never look like an empty-but-successful
        # pass (#19) — report it explicitly. Checkpoints stay untouched.
        report["error"] = f"dialog enumeration failed: {e}"
        return report
    report["enumerated"] = True

    db.mark_chats_seen(seen_rows)
    if yielded_in_scan:
        # The scan did not reach its stop point: keep the old watermark so
        # the next pass covers the rest; changes seen so far stay pending.
        report["yielded"] = True
        report["deferred"] = len(work)
        _record_last_pass(db, started, report)
        return report
    db.set_meta(_META_LAST_SCAN, started.isoformat())
    if stopped_early:
        # Chats an earlier pass saw change (or left with gaps) that this
        # enumeration did not reach: resolve them from the session cache.
        leftovers = (pending - seen_ids) & states.keys()
    else:
        # The whole dialog list was seen: a known chat missing from it was
        # left or deleted — forget its checkpoint instead of retrying it.
        db.forget_chat_states(states.keys() - seen_ids)
        db.set_meta(_META_LAST_FULL_SCAN, started.isoformat())
        db.set_meta(_META_FORCE_FULL, None)
        leftovers = set()

    for chat_id in sorted(leftovers):
        st = states.get(chat_id) or {}
        try:
            entity = await client.get_input_entity(chat_id)
        except Exception as e:
            log.debug("pending chat %s not in entity cache: %s", chat_id, e)
            # Not resolvable offline — let the next pass enumerate everything.
            db.set_meta(_META_FORCE_FULL, "1")
            report["deferred"] += 1
            continue
        work.append((chat_id, entity, st.get("chat_name") or str(chat_id), None))

    if max_chats is not None and len(work) > max_chats:
        report["deferred"] += len(work) - max_chats
        work = work[:max_chats]

    report["ok"] = report["unchanged"]
    report["total"] = report["unchanged"]
    for idx, (chat_id, entity, chat_name, top) in enumerate(work):
        if should_yield is not None and should_yield():
            report["yielded"] = True
            report["deferred"] += len(work) - idx
            break

        last_id = last_ids.get(chat_id, 0)
        # Progressive sync: use lower limit for first-time chat sync
        effective_limit = limit_per_chat
        if last_id == 0 and limit_per_chat > _FIRST_SYNC_LIMIT:
            effective_limit = _FIRST_SYNC_LIMIT
            log.debug("First sync for %s, limiting to %d messages", chat_name, effective_limit)

        new_count = 0
        try:
            # Heal integrity gaps left by earlier capped/interrupted passes
            # before advancing the checkpoint further (#22).
            if chat_id in gap_chats:
                gap_res = await fill_gaps(
                    client, db, entity, limit=effective_limit,
                    chat_id=chat_id, chat_name=chat_name,
                )
                new_count += gap_res["stored"]
                if gap_res["error"]:
                    raise RuntimeError(gap_res["error"])

            res = await fetch_history(
                client,
                entity,
                limit=effective_limit,
                db=db,
                min_id=last_id,
                chat_id=chat_id,
                chat_name=chat_name,
            )
            new_count += res["stored"]
            status = res["status"]
            error = res["error"]
        except Exception as e:
            status = "failed"
            error = str(e)
            console.print(f"  [red]✗ {chat_name}: {e}[/red]")

        # Advance the checkpoint: a complete fetch covers the dialog's top
        # message even when it was a skipped service message; otherwise
        # only what actually landed in the index counts.
        stored_top = db.get_last_msg_id(chat_id) or 0
        if status == "complete":
            db.mark_chat_synced(chat_id, chat_name, max(stored_top, top or 0))
        elif stored_top:
            db.mark_chat_synced(chat_id, chat_name, stored_top)

        report["results"][chat_id] = {
            "name": chat_name,
            "new": new_count,
            "status": status,
            "error": error,
        }
        report["synced"] += 1
        report["total"] += 1
        report["new_messages"] += new_count
        key = status if status in ("ok", "partial", "failed") else "ok"
        if status == "complete":
            key = "ok"
        report[key] += 1
        if on_chat_done and status != "failed":
            on_chat_done(chat_name, new_count, db.count(chat_id))

        # Anti-ban: sleep with random jitter between chat syncs
        if delay > 0 and idx < len(work) - 1:
            jitter = delay * random.uniform(-0.2, 0.2)
            await asyncio.sleep(delay + jitter)

    _record_last_pass(db, started, report)
    return report


def _record_last_pass(db: MessageDB, started: datetime, report: dict) -> None:
    keys = (
        "mode", "scanned", "unchanged", "synced", "deferred",
        "yielded", "failed", "new_messages",
    )
    db.set_meta(
        META_LAST_PASS,
        json.dumps(
            {
                "started_at": started.isoformat(),
                "finished_at": datetime.now(timezone.utc).isoformat(),
                **{k: report[k] for k in keys},
            }
        ),
    )


async def listen(
    client: TelegramClient,
    chats: list[str | int] | None = None,
    db: MessageDB | None = None,
):
    """Real-time listen for new messages in specified chats (or all chats)."""
    owns_db = db is None
    if db is None:
        db = MessageDB()

    try:
        me = await client.get_me()
        console.print(f"[green]✓[/green] Logged in as [bold]{me.first_name}[/bold] ({me.phone})")
        console.print("[dim]Listening for messages... Press Ctrl+C to stop.[/dim]")

        @client.on(events.NewMessage(chats=chats))
        async def handler(event):
            msg = event.message
            chat = await event.get_chat()
            sender = await event.get_sender()

            chat_name = (
                getattr(chat, "title", None) or getattr(chat, "first_name", None) or "Unknown"
            )
            sender_name = _get_sender_name(sender)
            content = msg.text or msg.message or ""

            ts = msg.date
            if ts and ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)

            meta = extract_message_meta(msg)
            marked = getattr(event, "chat_id", None) or marked_peer_id(chat)
            message_row = dict(
                chat_id=marked,
                chat_name=chat_name,
                msg_id=msg.id,
                sender_id=msg.sender_id,
                sender_name=sender_name,
                content=content,
                timestamp=ts or datetime.now(timezone.utc),
                reply_to_msg_id=meta["reply_to_msg_id"],
                has_media=meta["has_media"],
            )
            atts = (
                [dict(chat_id=marked, msg_id=msg.id, **meta["attachment"])]
                if meta["attachment"]
                else []
            )
            lnks = [dict(chat_id=marked, msg_id=msg.id, **link) for link in meta["links"]]
            db.store_batch([message_row], atts, lnks)

            time_str = ts.strftime("%H:%M:%S") if ts else "??:??:??"
            console.print(
                f"[dim]{time_str}[/dim] [cyan]{chat_name}[/cyan] | "
                f"[bold]{sender_name or 'Unknown'}[/bold]: {content[:200]}"
            )

        @client.on(events.MessageEdited(chats=chats))
        async def edited_handler(event):
            # Same pipeline as new messages — store_batch upserts the text
            # and refreshes FTS/links (#24).
            await handler(event)

        @client.on(events.MessageDeleted(chats=chats))
        async def deleted_handler(event):
            if event.chat_id is None:
                # Telegram does not say which private dialog these ids belong
                # to; deleting by bare msg_id would hit wrong chats.
                log.debug("delete event without chat: ids=%s", event.deleted_ids)
                return
            res = db.delete_messages(event.chat_id, list(event.deleted_ids))
            remove_local_files(res["files"])
            if res["messages"]:
                console.print(
                    f"[dim]deleted {res['messages']} message(s) in {event.chat_id}[/dim]"
                )

        status = "disconnected"
        try:
            await client.run_until_disconnected()
        except KeyboardInterrupt:
            status = "stopped"
            console.print("\n[yellow]Stopped listening.[/yellow]")
        finally:
            db_count = db.count()
            console.print(f"[green]Total messages in DB: {db_count}[/green]")
        return status
    finally:
        if owns_db:
            db.close()
