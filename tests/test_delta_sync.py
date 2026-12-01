"""Delta refresh: only dialogs whose top message moved are fetched."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from tg_cli import client as client_mod
from tg_cli.client import fetch_history, sync_all

NOW = datetime.now(timezone.utc)


@dataclass
class Ent:
    id: int
    title: str


@dataclass
class Msg:
    id: int
    text: str
    date: datetime
    sender_id: int = 1
    message: str | None = None
    _sender: object = None


@dataclass
class Chat:
    entity: Ent
    messages: list[Msg] = field(default_factory=list)
    pinned: bool = False
    top_override: int | None = None  # e.g. a service message we never store

    @property
    def top(self) -> int:
        if self.top_override is not None:
            return self.top_override
        return max((m.id for m in self.messages), default=0)

    @property
    def date(self) -> datetime:
        return max((m.date for m in self.messages), default=NOW - timedelta(days=365))

    def post(self, msg_id: int, text: str, when: datetime | None = None) -> None:
        self.messages.append(Msg(id=msg_id, text=text, date=when or datetime.now(timezone.utc)))


class DeltaClient:
    """Fake Telethon client with Telegram's dialog ordering semantics:
    pinned first, then newest top message first."""

    def __init__(self, chats: list[Chat]):
        self.chats = {c.entity.id: c for c in chats}
        self.history_calls: list[int] = []
        self.dialogs_yielded = 0
        self.fail_history: set[int] = set()
        self.uncached: set[int] = set()

    def _ordered(self) -> list[Chat]:
        chats = list(self.chats.values())
        pinned = [c for c in chats if c.pinned]
        rest = sorted((c for c in chats if not c.pinned), key=lambda c: c.date, reverse=True)
        return pinned + rest

    async def iter_dialogs(self):
        for chat in self._ordered():
            self.dialogs_yielded += 1
            yield SimpleNamespace(
                entity=chat.entity,
                name=chat.entity.title,
                dialog=SimpleNamespace(top_message=chat.top),
                date=chat.date,
                pinned=chat.pinned,
            )

    async def get_entity(self, chat):
        if isinstance(chat, Ent):
            return chat
        return self.chats[chat].entity

    async def get_input_entity(self, chat_id):
        if chat_id in self.uncached or chat_id not in self.chats:
            raise ValueError("not cached")
        return self.chats[chat_id].entity

    async def iter_messages(self, entity, limit, min_id=0, max_id=0):
        self.history_calls.append(entity.id)
        if entity.id in self.fail_history:
            raise RuntimeError("Telegram is having internal issues")
        msgs = sorted(self.chats[entity.id].messages, key=lambda m: -m.id)
        n = 0
        for m in msgs:
            if n >= limit:
                break
            if m.id <= min_id or (max_id and m.id >= max_id):
                continue
            yield m
            n += 1


def _chat(cid: int, n_msgs: int, *, age_hours: float = 48, pinned=False) -> Chat:
    base = NOW - timedelta(hours=age_hours)
    chat = Chat(entity=Ent(id=cid, title=f"chat{cid}"), pinned=pinned)
    for i in range(1, n_msgs + 1):
        chat.post(i, f"m{i}", base + timedelta(minutes=i))
    return chat


async def _pass(client, db, **kw):
    return await sync_all(client, db, limit_per_chat=100, delay=0, **kw)


@pytest.mark.asyncio
async def test_first_pass_scans_everything_then_unchanged_chats_cost_nothing(db):
    chats = [_chat(1, 3), _chat(2, 2), _chat(3, 4)]
    client = DeltaClient(chats)

    first = await _pass(client, db)
    assert first["mode"] == "full-scan"
    assert first["synced"] == 3 and first["new_messages"] == 9
    assert db.count() == 9

    client.history_calls.clear()
    second = await _pass(client, db)
    assert second["mode"] == "delta"
    assert second["synced"] == 0
    assert client.history_calls == []  # no history request for clean chats
    assert second["failed"] == 0 and second["deferred"] == 0


@pytest.mark.asyncio
async def test_only_changed_chat_is_fetched(db):
    chats = [_chat(1, 3), _chat(2, 2), _chat(3, 4)]
    client = DeltaClient(chats)
    await _pass(client, db)

    client.chats[2].post(3, "fresh news")
    client.history_calls.clear()
    report = await _pass(client, db)
    assert client.history_calls == [2]
    assert report["new_messages"] == 1
    assert set(report["results"]) == {2}


@pytest.mark.asyncio
async def test_enumeration_stops_at_dialogs_older_than_previous_scan(db):
    chats = [_chat(cid, 2, age_hours=24 + cid) for cid in range(1, 51)]
    client = DeltaClient(chats)
    await _pass(client, db)
    assert client.dialogs_yielded == 50

    client.chats[7].post(3, "ping")
    client.dialogs_yielded = 0
    report = await _pass(client, db)
    # chat 7 is now newest; the next dialog is already older than the
    # previous scan, so enumeration stops after two dialogs.
    assert client.dialogs_yielded == 2
    assert report["scanned"] == 2
    assert set(report["results"]) == {7}


@pytest.mark.asyncio
async def test_pinned_dialogs_do_not_stop_enumeration(db):
    old_pinned = _chat(1, 2, age_hours=500, pinned=True)
    client = DeltaClient([old_pinned, _chat(2, 2), _chat(3, 2, age_hours=100)])
    await _pass(client, db)

    client.chats[2].post(3, "new")
    client.dialogs_yielded = 0
    report = await _pass(client, db)
    assert set(report["results"]) == {2}
    assert client.dialogs_yielded == 3  # pinned + changed + first old one


@pytest.mark.asyncio
async def test_service_message_top_is_not_refetched_forever(db):
    chat = _chat(1, 3)
    chat.top_override = 4  # e.g. "pinned a message" — skipped by ingest
    client = DeltaClient([chat])
    await _pass(client, db)
    assert db.get_last_msg_id(1) == 3

    client.history_calls.clear()
    report = await _pass(client, db)
    assert report["synced"] == 0
    assert client.history_calls == []


@pytest.mark.asyncio
async def test_failed_chat_stays_pending_even_beyond_stop_point(db):
    chats = [_chat(1, 2, age_hours=10), _chat(2, 2, age_hours=20), _chat(3, 2, age_hours=30)]
    client = DeltaClient(chats)
    await _pass(client, db)

    client.chats[3].post(3, "lost?", NOW - timedelta(hours=29))  # stays oldest
    client.fail_history = {3}
    # Make the delta pass see chat 3 by forcing a full scan once.
    db.set_meta("force_full_scan", "1")
    failed = await _pass(client, db)
    assert failed["failed"] == 1

    client.fail_history = set()
    client.history_calls.clear()
    client.dialogs_yielded = 0
    healed = await _pass(client, db)
    assert healed["mode"] == "delta"
    assert client.dialogs_yielded == 1  # stopped at the first (old) dialog…
    assert client.history_calls == [3]  # …yet the pending chat was retried
    assert healed["failed"] == 0
    assert db.get_last_msg_id(3) == 3


@pytest.mark.asyncio
async def test_unresolvable_pending_chat_forces_next_full_scan(db):
    chats = [_chat(1, 2, age_hours=10), _chat(2, 2, age_hours=30)]
    client = DeltaClient(chats)
    await _pass(client, db)
    client.chats[2].post(3, "x", NOW - timedelta(hours=29))
    client.fail_history = {2}
    db.set_meta("force_full_scan", "1")
    await _pass(client, db)

    client.fail_history = set()
    client.uncached = {2}
    report = await _pass(client, db)
    assert report["deferred"] == 1
    nxt = await _pass(client, db)
    assert nxt["mode"] == "full-scan"
    assert db.get_last_msg_id(2) == 3


@pytest.mark.asyncio
async def test_should_yield_stops_pass_and_leaves_rest_pending(db):
    chats = [_chat(cid, 2) for cid in (1, 2, 3)]
    client = DeltaClient(chats)
    calls = {"n": 0}

    def _yield_after_one():
        # 3 checks during enumeration, then one per chat before fetching
        calls["n"] += 1
        return calls["n"] > 4

    report = await _pass(client, db, should_yield=_yield_after_one)
    assert report["yielded"] is True
    assert report["synced"] == 1
    assert report["deferred"] == 2

    rest = await _pass(client, db)
    assert rest["synced"] == 2
    assert db.count() == 6


@pytest.mark.asyncio
async def test_full_flag_fetches_every_dialog(db):
    client = DeltaClient([_chat(1, 2), _chat(2, 2)])
    await _pass(client, db)
    client.history_calls.clear()
    report = await _pass(client, db, full=True)
    assert report["mode"] == "full"
    assert sorted(client.history_calls) == [1, 2]
    assert report["new_messages"] == 0


@pytest.mark.asyncio
async def test_periodic_full_scan_safety_net(db, monkeypatch):
    client = DeltaClient([_chat(1, 2)])
    await _pass(client, db)
    stale = (datetime.now(timezone.utc) - client_mod.FULL_SCAN_INTERVAL - timedelta(minutes=1))
    db.set_meta("last_full_scan_at", stale.isoformat())
    report = await _pass(client, db)
    assert report["mode"] == "full-scan"


@pytest.mark.asyncio
async def test_departed_dialog_checkpoint_is_forgotten_on_full_scan(db):
    client = DeltaClient([_chat(1, 2), _chat(2, 2)])
    await _pass(client, db)
    assert set(db.get_chat_sync_states()) == {1, 2}
    del client.chats[2]
    db.set_meta("force_full_scan", "1")
    await _pass(client, db)
    assert set(db.get_chat_sync_states()) == {1}


@pytest.mark.asyncio
async def test_upgrade_from_pre_delta_index_does_not_refetch(db):
    """Existing installs: messages already indexed, no checkpoints yet."""
    chats = [_chat(1, 3), _chat(2, 2)]
    client = DeltaClient(chats)
    await _pass(client, db)
    db.conn.execute("DELETE FROM chat_sync_state")
    db.conn.execute("DELETE FROM sync_meta")
    db.conn.commit()

    client.history_calls.clear()
    report = await _pass(client, db)
    assert report["mode"] == "full-scan"
    assert client.history_calls == []
    assert report["unchanged"] == 2


@pytest.mark.asyncio
async def test_delete_chat_resets_checkpoint(db):
    client = DeltaClient([_chat(1, 3)])
    await _pass(client, db)
    db.delete_chat(1)
    db.set_meta("force_full_scan", "1")
    await _pass(client, db)
    assert db.count(1) == 3


@pytest.mark.asyncio
async def test_fetch_history_skips_get_entity_for_resolved_peers(db):
    from telethon.tl.types import InputPeerChannel

    peer = InputPeerChannel(channel_id=777, access_hash=1)

    class NoGetEntity:
        async def get_entity(self, chat):  # pragma: no cover - must not run
            raise AssertionError("get_entity must not be called for a TL peer")

        async def iter_messages(self, entity, limit, min_id=0, max_id=0):
            assert entity is peer
            yield Msg(id=1, text="hi", date=NOW)

    res = await fetch_history(
        NoGetEntity(), peer, db=db, limit=10, chat_id=-100777, chat_name="Chan"
    )
    assert res["status"] == "complete"
    assert db.count(-100777) == 1


@pytest.mark.asyncio
async def test_yield_during_enumeration_keeps_watermark_and_pending(db):
    chats = [_chat(cid, 2, age_hours=cid) for cid in range(1, 6)]
    client = DeltaClient(chats)
    await _pass(client, db)
    watermark = db.get_meta("last_scan_started_at")

    client.chats[1].post(3, "new")
    db.set_meta("force_full_scan", "1")
    asked = iter([False, True])  # yield on the second dialog
    report = await _pass(client, db, should_yield=lambda: next(asked, True))
    assert report["yielded"] is True and report["synced"] == 0
    assert report["deferred"] == 1  # chat 1 was seen dirty before yielding
    assert db.get_meta("last_scan_started_at") == watermark

    nxt = await _pass(client, db)
    assert set(nxt["results"]) == {1}
    assert db.get_last_msg_id(1) == 3
