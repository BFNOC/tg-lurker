from __future__ import annotations

import asyncio
import csv
import hashlib
import socket
import io
import os
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from telethon import utils
from telethon.errors import (
    AuthKeyDuplicatedError,
    AuthKeyNotFound,
    AuthKeyUnregisteredError,
    ChatAdminRequiredError,
    FloodError,
    FloodPremiumWaitError,
    FloodWaitError,
    PeerFloodError,
    RpcCallFailError,
    TimedOutError,
)
from telethon.tl import functions
from telethon.tl.types import (
    Channel,
    ChannelForbidden,
    ChannelParticipantAdmin,
    ChannelParticipantCreator,
    ChannelParticipantsAdmins,
    Chat,
    ChatAdminRights,
    ChatEmpty,
    ChatParticipant,
    ChatParticipantCreator,
    ChatParticipants,
    ChatParticipantsForbidden,
    InputChannel,
    InputPeerChannel,
    InputPeerChat,
    PeerChannel,
    User,
    Username,
)
from telethon.tl.types.channels import ChannelParticipants

import bot as bot_module
from bot import Bot, extract_tg_links, public_username
from config import Config
from database import Database
from dedup import DedupEngine
from rejoin_export import _cell, read_rows, rejoin_csv
from web import create_app
from web.auth import CSRF_COOKIE

REPO = Path(__file__).resolve().parent.parent
BOM = "\N{ZERO WIDTH NO-BREAK SPACE}"
TZ = ZoneInfo("Asia/Shanghai")
DAY = 86400
WEEK = 7 * DAY
T0 = 1_764_748_800  # 2025-12-03T08:00:00Z
MEGA = utils.get_peer_id(PeerChannel(101))
BROADCAST = utils.get_peer_id(PeerChannel(102))
BASIC = -3
PEERS = {
    MEGA: (InputPeerChannel(101, 1), "megagroup"),
    BROADCAST: (InputPeerChannel(102, 2), "broadcast"),
    BASIC: (InputPeerChat(3), "basic"),
}


def _config(db_path: str) -> Config:
    return Config(
        api_id=1, api_hash="hash", owner_id=1, llm_base_url="https://example.test/v1", llm_api_key="sk-test",
        db_path=db_path, session_path="./data/test.session", web_password="secret",
    )


def _user(uid, first, username=None, bot=False):
    return User(id=uid, first_name=first, username=username, bot=bot)


def _channel(cid, title, username=None, broadcast=False):
    return Channel(id=cid, title=title, photo=None, date=None, username=username, broadcast=broadcast,
                   megagroup=not broadcast)


class FakeClient:
    """Serves canned replies per (marked group id, request type); exception replies are raised."""

    def __init__(self, replies: dict, on_call=None):
        self.replies = replies
        self.on_call = on_call
        self.calls: list[tuple[int, str]] = []

    async def __call__(self, request):
        if isinstance(request, functions.messages.GetFullChatRequest):
            gid = -request.chat_id
        else:
            gid = utils.get_peer_id(PeerChannel(request.channel.channel_id))
        if isinstance(request, functions.channels.GetParticipantsRequest):
            assert isinstance(request.filter, ChannelParticipantsAdmins)
        name = type(request).__name__
        self.calls.append((gid, name))
        if self.on_call:
            await self.on_call(gid, name)
        reply = self.replies[(gid, name)].pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply


def _mega_full(about="备用群 t.me/+backup 频道 @mega_news，邮箱 a@b.com", linked=True):
    chats = [_channel(101, "超级群")]
    if linked:
        chats.append(_channel(555, "官方频道", username="mega_news", broadcast=True))
    return SimpleNamespace(full_chat=SimpleNamespace(id=101, about=about, linked_chat_id=555), chats=chats, users=[])


def _broadcast_full(linked_id=None, chats=()):
    return SimpleNamespace(full_chat=SimpleNamespace(id=102, about="", linked_chat_id=linked_id),
                           chats=[_channel(102, "频道", broadcast=True), *chats], users=[])


def _basic_full(participants=None, users=()):
    if participants is None:
        participants = ChatParticipants(
            chat_id=3, participants=[ChatParticipantCreator(1), ChatParticipant(9, 1, datetime(2026, 1, 1))], version=1,
        )
    return SimpleNamespace(full_chat=SimpleNamespace(id=3, about="小群", participants=participants),
                           chats=[], users=list(users))


def _mega_admins():
    """Real TL shape: `users` also carries the non-admin who promoted an admin."""
    rights = ChatAdminRights()
    return ChannelParticipants(
        count=3,
        participants=[
            ChannelParticipantCreator(user_id=1, admin_rights=rights),
            ChannelParticipantAdmin(user_id=2, promoted_by=9, date=datetime(2026, 1, 1), admin_rights=rights),
            ChannelParticipantAdmin(user_id=3, promoted_by=1, date=datetime(2026, 1, 1), admin_rights=rights),
        ],
        chats=[],
        users=[_user(1, "群主", "owner1"), _user(2, "无名"), _user(3, "机器人", "helper_bot", bot=True),
               _user(9, "提拔人", "promoter9")],
    )


class Clock:
    def __init__(self, now: int = T0):
        self.now = now

    def time(self):
        return self.now


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_module, "REJOIN_REQUEST_GAP", (0, 0))
    clock = Clock()
    monkeypatch.setattr(bot_module.time, "time", clock.time)
    db = Database(str(tmp_path / "t.db"))
    asyncio.run(db.connect())
    for gid, name in ((MEGA, "超级群"), (BROADCAST, "频道"), (BASIC, "小群")):
        asyncio.run(db.sync_group(gid, name, None, T0))
    asyncio.run(db.set_setting("rejoin_info_enabled", "true"))
    b = Bot(_config(str(tmp_path / "t.db")), db, DedupEngine())
    b._sync_peers = dict(PEERS)
    b._last_sync_at = T0
    b._running = True
    yield db, b, clock
    asyncio.run(db.close())


def _rows(db) -> dict[int, dict]:
    return {r["group_id"]: r for r in asyncio.run(db.get_group_rejoin_rows())}


def _fetch(b, gid, name="群"):
    return asyncio.run(b._fetch_rejoin_info(gid, name, *b._sync_peers[gid]))


def _login(client) -> str:
    client.post("/login", data={"password": "secret"}, follow_redirects=False)
    return client.cookies.get(CSRF_COOKIE, "")


def _record_sleeps(monkeypatch, hook=None) -> list:
    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)
        if hook:
            await hook(seconds)

    monkeypatch.setattr(bot_module.asyncio, "sleep", fake_sleep)
    return slept


# --- pure helpers ---

def test_extract_tg_links_keeps_order_queries_and_rejects_lookalikes():
    text = (
        "群 http://t.me/+abc_D-1 频道 @chan_one 备用 telegram.me/joinchat/XYZ 联系@owner1 "
        "代理 t.me/proxy?server=example.org&port=443 中文t.me/name。见 t.me/last. 重复 https://t.me/+abc_D-1 @chan_one "
        "备用 https://backupgroup.t.me 和 www.t.me/wwwgroup 私聊 t.me/owner2?text=申请进群，谢谢"
    )
    assert extract_tg_links(text) == [
        "https://t.me/+abc_D-1", "https://t.me/chan_one", "https://t.me/joinchat/XYZ", "https://t.me/owner1",
        "https://t.me/proxy?server=example.org&port=443", "https://t.me/name", "https://t.me/last",
        "https://t.me/backupgroup", "https://t.me/wwwgroup", "https://t.me/owner2?text=申请进群",
    ]
    too_long = "@" + "a" * 39
    lookalikes = f"about.me/john https://not.me/abc a.b@t.me/x x@mail.com user@gmail.com {too_long}"
    assert extract_tg_links(lookalikes) == []
    assert extract_tg_links("") == []


def test_public_username_falls_back_to_active_usernames():
    assert public_username(SimpleNamespace(username="main")) == "main"
    multi = SimpleNamespace(username=None, usernames=[Username("old", active=False), Username("live", active=True)])
    assert public_username(multi) == "live"
    assert public_username(SimpleNamespace(username=None, usernames=None)) is None


# --- dialog sync ---

def _dialog(gid, entity):
    peer = InputPeerChannel(entity.id, 1) if isinstance(entity, Channel) else InputPeerChat(entity.id)
    return SimpleNamespace(id=gid, name=entity.title, entity=entity, input_entity=peer)


def test_sync_records_username_time_and_current_memberships(env):
    db, b, clock = env

    def client(*dialogs):
        async def gen():
            for d in dialogs:
                yield d
        return SimpleNamespace(iter_dialogs=gen)

    mega = _channel(101, "超级群", username="pubgroup")
    left = Channel(id=102, title="频道", photo=None, date=None, broadcast=True, left=True)
    migrated = Chat(id=3, title="小群", photo=None, participants_count=1, date=None, version=1, deactivated=True,
                    migrated_to=InputChannel(101, 1))
    clock.now = T0 + 100
    b._client = client(_dialog(MEGA, mega), _dialog(BROADCAST, left), _dialog(BASIC, migrated))
    asyncio.run(b._sync_groups())
    rows = _rows(db)
    assert (rows[MEGA]["public_username"], rows[MEGA]["synced_at"]) == ("pubgroup", T0 + 100)
    assert (rows[BROADCAST]["synced_at"], rows[BASIC]["synced_at"]) == (T0, T0)  # left / migrated: not seen now
    assert set(b._sync_peers) == {MEGA} and b._last_sync_at == T0 + 100
    assert b._sync_peers[MEGA] == (InputPeerChannel(101, 1), "megagroup")

    asyncio.run(db.upsert_group(MEGA, "改名"))  # name-only callers must not wipe the username
    assert _rows(db)[MEGA]["public_username"] == "pubgroup"

    clock.now = T0 + 200
    b._client = client(_dialog(MEGA, _channel(101, "超级群")))  # went private: a released username must not linger
    asyncio.run(b._sync_groups())
    assert (_rows(db)[MEGA]["public_username"], _rows(db)[MEGA]["synced_at"]) == (None, T0 + 200)
    assert _rows(db)[BASIC]["synced_at"] == T0  # absent from this sync: keeps its last-seen time


# --- one group fetch ---

def test_megagroup_saves_about_links_linked_channel_and_only_listed_admins(env, caplog):
    db, b, clock = env

    async def later(gid, name):
        if name == "GetParticipantsRequest":
            clock.now = T0 + 100  # admin answer arrives later than the about answer

    b._client = FakeClient({
        (MEGA, "GetFullChannelRequest"): [_mega_full()],
        (MEGA, "GetParticipantsRequest"): [_mega_admins()],
    }, on_call=later)
    with caplog.at_level("INFO"):
        assert _fetch(b, MEGA, "超级群")
    row = _rows(db)[MEGA]
    assert row["about"].startswith("备用群")
    assert row["about_links"] == "https://t.me/+backup https://t.me/mega_news"
    assert row["linked_chat"] == "https://t.me/mega_news"
    assert row["admins"] == "群主 @owner1"  # no-username admin, bot and the non-admin promoter all dropped
    assert (row["about_fetched_at"], row["admins_fetched_at"], row["checked_at"]) == (T0, T0 + 100, T0 + 100)
    assert row["last_error"] is None
    assert f"Rejoin info saved group='超级群'({MEGA})" in caplog.text and "admins=1" in caplog.text


def test_broadcast_channel_skips_admin_lookup(env):
    db, b, _clock = env
    b._client = FakeClient({(BROADCAST, "GetFullChannelRequest"): [_broadcast_full(777, [_channel(777, "讨论组")])]})
    assert _fetch(b, BROADCAST)
    assert b._client.calls == [(BROADCAST, "GetFullChannelRequest")]
    row = _rows(db)[BROADCAST]
    assert (row["linked_chat"], row["about_links"]) == ("讨论组（私有）", "")
    assert (row["admins"], row["admins_fetched_at"]) == (None, None)  # not looked up, not "no admins"


def test_basic_group_reads_admins_from_full_chat(env):
    db, b, _clock = env
    full = _basic_full(users=[_user(1, "群主", "owner1"), _user(9, "成员", "member9")])
    b._client = FakeClient({(BASIC, "GetFullChatRequest"): [full]})
    assert _fetch(b, BASIC)
    assert b._client.calls == [(BASIC, "GetFullChatRequest")]
    row = _rows(db)[BASIC]
    assert (row["admins"], row["linked_chat"]) == ("群主 @owner1", "")


@pytest.mark.parametrize("linked_entity", [None, ChatEmpty(555), ChannelForbidden(555, 1, "官方频道")])
def test_unresolved_linked_chat_keeps_previous_link_and_records_error(env, linked_entity):
    db, b, clock = env
    broken = _mega_full("新简介", linked=False)
    if linked_entity is not None:
        broken.chats.append(linked_entity)
    b._client = FakeClient({
        (MEGA, "GetFullChannelRequest"): [_mega_full(), broken],
        (MEGA, "GetParticipantsRequest"): [_mega_admins(), _mega_admins()],
    })
    _fetch(b, MEGA)
    clock.now = T0 + 10
    assert not _fetch(b, MEGA)
    row = _rows(db)[MEGA]
    assert row["linked_chat"] == "https://t.me/mega_news"  # not replaced by an inaccessible placeholder
    assert row["about"] == "新简介" and row["admins_fetched_at"] == T0 + 10  # the rest still saved
    assert row["last_error"] == f"linked: chat 555 unresolved ({type(linked_entity).__name__})"


def test_steps_fail_independently_and_keep_their_last_good_values(env, caplog):
    db, b, clock = env
    b._client = FakeClient({
        (MEGA, "GetFullChannelRequest"): [_mega_full(), RuntimeError("boom"), _mega_full("新简介")],
        (MEGA, "GetParticipantsRequest"): [_mega_admins(), _mega_admins(), ChatAdminRequiredError(request=None)],
    })
    _fetch(b, MEGA, "超级群")
    good = _rows(db)[MEGA]
    about_side = ("about", "about_links", "linked_chat", "about_fetched_at")

    clock.now = T0 + 10  # about fails: admins still refreshed, about side untouched
    with caplog.at_level("WARNING"):
        assert not _fetch(b, MEGA, "超级群")
    row = _rows(db)[MEGA]
    assert {k: row[k] for k in about_side} == {k: good[k] for k in about_side}
    assert (row["admins"], row["admins_fetched_at"]) == (good["admins"], T0 + 10)
    assert (row["checked_at"], row["last_error"]) == (T0 + 10, "full: RuntimeError: boom")
    assert f"Rejoin info failed group='超级群'({MEGA}) saved=['admins']" in caplog.text

    clock.now = T0 + 20  # admins fail: about refreshed, admins keep their old value and time
    assert not _fetch(b, MEGA, "超级群")
    row = _rows(db)[MEGA]
    assert (row["about"], row["about_fetched_at"]) == ("新简介", T0 + 20)
    assert (row["admins"], row["admins_fetched_at"]) == (good["admins"], T0 + 10)
    assert row["last_error"].startswith("admins: ChatAdminRequiredError: ")

    b._client.replies[(MEGA, "GetFullChannelRequest")].append(_mega_full())
    b._client.replies[(MEGA, "GetParticipantsRequest")].append(_mega_admins())
    assert _fetch(b, MEGA, "超级群")
    assert _rows(db)[MEGA]["last_error"] is None  # a clean check clears the error


def test_hidden_basic_group_members_are_an_admin_error(env):
    db, b, _clock = env
    b._client = FakeClient({(BASIC, "GetFullChatRequest"): [_basic_full(ChatParticipantsForbidden(3))]})
    assert not _fetch(b, BASIC)
    row = _rows(db)[BASIC]
    assert row["last_error"] == "admins: ValueError: participants hidden (ChatParticipantsForbidden)"
    assert row["about"] == "小群"


# --- pacing, rate limits, account-wide failures ---

def test_every_request_waits_30_to_60_seconds_first(env, monkeypatch):
    db, b, _clock = env
    monkeypatch.setattr(bot_module, "REJOIN_REQUEST_GAP", (30, 60))
    slept = _record_sleeps(monkeypatch)
    b._client = FakeClient({
        (MEGA, "GetFullChannelRequest"): [_mega_full()],
        (MEGA, "GetParticipantsRequest"): [_mega_admins()],
    })
    assert _fetch(b, MEGA)
    assert len(slept) == 2 and all(30 <= s <= 60 for s in slept)


def test_flood_wait_is_honored_and_logged_then_succeeds(env, monkeypatch, caplog):
    db, b, _clock = env
    slept = _record_sleeps(monkeypatch)
    b._client = FakeClient({
        (MEGA, "GetFullChannelRequest"): [FloodPremiumWaitError(request=None, capture=90), _mega_full()],
        (MEGA, "GetParticipantsRequest"): [_mega_admins()],
    })
    with caplog.at_level("WARNING"):
        assert _fetch(b, MEGA, "超级群")
    assert 90 in slept
    assert f"Rejoin info FloodPremiumWaitError 90s group='超级群'({MEGA}) step=full attempt=1/3" in caplog.text


def test_third_flood_wait_ends_the_pass_unsaved_without_waiting_again(env, monkeypatch, caplog):
    db, b, _clock = env
    slept = _record_sleeps(monkeypatch)
    b._sync_peers = {g: PEERS[g] for g in (BROADCAST, MEGA)}
    asyncio.run(db.save_group_rejoin_info(MEGA, T0 - WEEK - 1, about="x"))  # due, but after never-checked BROADCAST
    flood = [FloodWaitError(request=None, capture=70 + i) for i in range(3)]
    b._client = FakeClient({(BROADCAST, "GetFullChannelRequest"): flood})
    with caplog.at_level("INFO"):
        asyncio.run(b._run_rejoin_pass())
    assert b._client.calls == [(BROADCAST, "GetFullChannelRequest")] * 3  # MEGA never requested
    assert [s for s in slept if s >= 70] == [70, 71]  # gave up at the third instead of sleeping it out
    for attempt, seconds in ((1, 70), (2, 71), (3, 72)):
        assert f"FloodWaitError {seconds}s group='频道'({BROADCAST}) step=full attempt={attempt}/3" in caplog.text
    reason = "full: FloodWaitError 3 times in a row, last 72s"
    assert f"Rejoin info interrupted group='频道'({BROADCAST}): {reason}" in caplog.text
    assert f"Rejoin info pass stopped ({reason}): {{'ok': 0, 'failed': 0, 'skipped': 0}} left=2" in caplog.text
    assert _rows(db)[BROADCAST]["checked_at"] is None  # stays due; Telethon holds the deadline meanwhile


@pytest.mark.parametrize("error", [
    ConnectionError("Cannot send requests while disconnected"),
    socket.gaierror(-3, "Temporary failure in name resolution"),  # failed auto-reconnect handed to the request
    TimeoutError("proxy timed out"),
    AuthKeyUnregisteredError(request=None),
    AuthKeyDuplicatedError(request=None),
    AuthKeyNotFound(),
    PeerFloodError(request=None),
    RpcCallFailError(request=None),  # Telegram-side error left after Telethon's own retries
    TimedOutError(request=None, message="Timeout"),
    FloodError(request=None, message="FLOOD"),  # a bare 420 carries no wait to honor
    asyncio.CancelledError(),  # Telethon cancels in-flight requests on a disconnect without error
])
def test_account_wide_failures_end_the_pass_without_blaming_groups(env, caplog, error):
    db, b, _clock = env
    b._client = FakeClient({(BROADCAST, "GetFullChannelRequest"): [error]})
    with caplog.at_level("INFO"):
        asyncio.run(b._run_rejoin_pass())
    assert b._client.calls == [(BROADCAST, "GetFullChannelRequest")]  # stopped before MEGA and BASIC
    assert all(r["checked_at"] is None for r in _rows(db).values())  # nobody marked failed; all retried next hour
    assert "Rejoin info pass stopped (full: " in caplog.text


# --- scheduling and the switch ---

def _due(db, now):
    return [g["group_id"] for g in asyncio.run(db.get_due_rejoin_groups(now - WEEK))]


def test_due_groups_follow_the_weekly_boundary_oldest_first(env):
    db, b, _clock = env
    assert set(_due(db, T0)) == {MEGA, BROADCAST, BASIC}  # never checked: all due

    asyncio.run(db.save_group_rejoin_info(MEGA, T0, about="a"))
    asyncio.run(db.save_group_rejoin_info(BROADCAST, T0 + 5, about="b"))
    asyncio.run(db.save_group_rejoin_info(BASIC, T0 + 3, error="full: X"))  # errors wait a week too
    assert _due(db, T0 + WEEK - 1) == []
    assert _due(db, T0 + WEEK) == [MEGA]
    assert _due(db, T0 + WEEK + 5) == [MEGA, BASIC, BROADCAST]  # least recently checked first


def test_pass_checks_disabled_groups_but_only_current_memberships(env):
    db, b, _clock = env
    asyncio.run(db.toggle_group(BASIC, False))  # monitoring off, still a member: checked
    del b._sync_peers[MEGA]  # not a member any more: never requested
    b._client = FakeClient({
        (BROADCAST, "GetFullChannelRequest"): [_broadcast_full()],
        (BASIC, "GetFullChatRequest"): [_basic_full()],
    })
    asyncio.run(b._run_rejoin_pass())
    assert {gid for gid, _ in b._client.calls} == {BROADCAST, BASIC}
    assert _rows(db)[MEGA]["checked_at"] is None


def test_group_left_during_the_pass_is_skipped(env, caplog):
    db, b, _clock = env

    async def refresh_without_basic(gid, name):
        b._sync_peers = {g: PEERS[g] for g in (MEGA, BROADCAST)}  # a refresh finished meanwhile

    asyncio.run(db.save_group_rejoin_info(MEGA, T0, about="x"))  # only BROADCAST and BASIC due
    b._client = FakeClient({(BROADCAST, "GetFullChannelRequest"): [_broadcast_full()]}, on_call=refresh_without_basic)
    with caplog.at_level("INFO"):
        asyncio.run(b._run_rejoin_pass())
    assert b._client.calls == [(BROADCAST, "GetFullChannelRequest")]
    assert "{'ok': 1, 'failed': 0, 'skipped': 1}" in caplog.text


def test_stale_membership_list_is_resynced_before_a_pass(env, caplog):
    db, b, clock = env

    class SyncingClient(FakeClient):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self.syncs = 0

        async def iter_dialogs(self):
            self.syncs += 1
            yield _dialog(MEGA, _channel(101, "超级群"))  # left BROADCAST and BASIC since startup

    b._client = SyncingClient({
        (MEGA, "GetFullChannelRequest"): [_mega_full()],
        (MEGA, "GetParticipantsRequest"): [_mega_admins()],
    })
    b._sync_peers = {MEGA: PEERS[MEGA]}
    clock.now = T0 + DAY - 1
    with caplog.at_level("INFO"):
        asyncio.run(b._run_rejoin_pass())  # synced less than a day ago: the in-memory list is used as is
    assert b._client.syncs == 0 and {gid for gid, _ in b._client.calls} == {MEGA}

    asyncio.run(db.conn.execute("DELETE FROM group_rejoin_info"))
    asyncio.run(db.conn.commit())
    b._client.calls.clear()
    b._client.replies = {(MEGA, "GetFullChannelRequest"): [_mega_full()],
                         (MEGA, "GetParticipantsRequest"): [_mega_admins()]}
    b._sync_peers = dict(PEERS)
    clock.now = T0 + DAY
    with caplog.at_level("INFO"):
        asyncio.run(b._run_rejoin_pass())
    assert b._client.syncs == 1 and b._client.calls == [(MEGA, "GetFullChannelRequest"), (MEGA, "GetParticipantsRequest")]
    assert "Rejoin info: due=3 member_due=1 member_of=1" in caplog.text


def test_group_left_right_before_a_send_is_not_requested(env, caplog):
    db, b, _clock = env

    async def leave_mega(gid, name):
        b._sync_peers.pop(MEGA, None)

    b._sync_peers = {MEGA: PEERS[MEGA]}
    b._client = FakeClient({(MEGA, "GetFullChannelRequest"): [_mega_full()]}, on_call=leave_mega)
    with caplog.at_level("INFO"):
        asyncio.run(b._run_rejoin_pass())
    assert b._client.calls == [(MEGA, "GetFullChannelRequest")]  # admins request not sent
    assert "Rejoin info pass stopped (admins: no longer a member)" in caplog.text
    assert _rows(db)[MEGA]["checked_at"] is None


def test_incomplete_admin_list_keeps_the_previous_roster(env):
    db, b, clock = env
    partial = _mega_admins()
    partial.count = 5
    b._client = FakeClient({
        (MEGA, "GetFullChannelRequest"): [_mega_full(), _mega_full()],
        (MEGA, "GetParticipantsRequest"): [_mega_admins(), partial],
    })
    _fetch(b, MEGA)
    clock.now = T0 + 10
    assert not _fetch(b, MEGA)
    row = _rows(db)[MEGA]
    assert (row["admins"], row["admins_fetched_at"]) == ("群主 @owner1", T0)
    assert row["last_error"] == "admins: ValueError: incomplete list 3/5"


def test_switching_off_mid_request_stops_before_the_next_send(env):
    db, b, _clock = env

    async def switch_off(gid, name):
        await db.set_setting("rejoin_info_enabled", "false")

    asyncio.run(db.save_group_rejoin_info(BROADCAST, T0, about="x"))  # due: MEGA and BASIC
    b._client = FakeClient({(MEGA, "GetFullChannelRequest"): [_mega_full()]}, on_call=switch_off)
    asyncio.run(b._run_rejoin_pass())
    assert b._client.calls == [(MEGA, "GetFullChannelRequest")]  # neither MEGA's admins nor BASIC sent
    assert _rows(db)[MEGA]["checked_at"] is None  # interrupted group saved nothing and stays due


def test_switching_off_during_a_flood_wait_stops_the_retry(env, monkeypatch):
    db, b, _clock = env

    async def switch_off_on_flood(seconds):
        if seconds == 90:
            await db.set_setting("rejoin_info_enabled", "false")

    _record_sleeps(monkeypatch, switch_off_on_flood)
    b._sync_peers = {BROADCAST: PEERS[BROADCAST]}
    b._client = FakeClient({(BROADCAST, "GetFullChannelRequest"): [FloodWaitError(request=None, capture=90)]})
    asyncio.run(b._run_rejoin_pass())
    assert b._client.calls == [(BROADCAST, "GetFullChannelRequest")]
    assert _rows(db)[BROADCAST]["checked_at"] is None


def test_worker_runs_passes_only_while_enabled(env, monkeypatch):
    db, b, _clock = env
    monkeypatch.setattr(bot_module, "REJOIN_CHECK_INTERVAL", 0.01)
    passes = []

    async def fake_pass():
        passes.append(1)

    b._run_rejoin_pass = fake_pass

    async def run_worker():
        b._running = True
        b._ready.set()
        task = asyncio.create_task(b._rejoin_info_worker())
        await asyncio.sleep(0.05)
        b._running = False
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(db.set_setting("rejoin_info_enabled", "false"))
    asyncio.run(run_worker())
    assert passes == []
    asyncio.run(db.set_setting("rejoin_info_enabled", "true"))
    asyncio.run(run_worker())
    assert passes


# --- web and export ---

def test_settings_store_a_canonical_switch_value(env, tmp_path):
    db, _b, _clock = env
    asyncio.run(db.conn.execute("DELETE FROM settings WHERE key = 'rejoin_info_enabled'"))
    asyncio.run(db.conn.commit())
    app = create_app(_config(str(tmp_path / "t.db")), db)
    with TestClient(app) as client:
        csrf = _login(client)
        page = client.get("/settings").text
        assert '<option value="false" selected>已禁用（默认）</option>' in page  # fresh install: off
        client.post("/settings", data={"rejoin_info_enabled": " True ", "csrf_token": csrf})
        assert asyncio.run(db.get_setting("rejoin_info_enabled")) == "true"
        client.post("/settings", data={"summary_cron": "0 22 * * *", "csrf_token": csrf})  # field absent: untouched
        assert asyncio.run(db.get_setting("rejoin_info_enabled")) == "true"
        client.post("/settings", data={"rejoin_info_enabled": "yes", "csrf_token": csrf})
        assert asyncio.run(db.get_setting("rejoin_info_enabled")) == "false"


def test_manual_links_route_and_native_form(env, tmp_path):
    db, _b, _clock = env
    app = create_app(_config(str(tmp_path / "t.db")), db)
    with TestClient(app) as client:
        assert client.get("/groups/export", follow_redirects=False).status_code in (302, 303)
        assert client.post("/groups/-3/links", data={"manual_links": "x"},
                           follow_redirects=False).status_code in (302, 303)
        csrf = _login(client)
        page = client.get("/groups")
        assert page.headers["cache-control"] == "private, no-store"
        # The form also works without HTMX: native POST to the route with the CSRF token as a field.
        assert 'method="post" action="/groups/-3/links"' in page.text
        assert f'name="csrf_token" value="{csrf}"' in page.text
        form = {"manual_links": "  https://t.me/+private_invite  "}
        assert client.post("/groups/-3/links", data=form).status_code == 403
        native = client.post("/groups/-3/links", data={**form, "csrf_token": csrf}, follow_redirects=False)
        assert native.status_code == 303 and native.headers["location"] == "/groups#group-row--3"
        response = client.post("/groups/-3/links", data={**form, "csrf_token": csrf}, headers={"HX-Request": "true"})
        assert response.status_code == 200 and "已手填" in response.text
        assert _rows(db)[BASIC]["manual_links"] == "https://t.me/+private_invite"
        assert client.post("/groups/-999/links", data={**form, "csrf_token": csrf}).status_code == 404
        assert client.post("/groups/-3/links", data={"csrf_token": csrf}).status_code == 400
        assert _rows(db)[BASIC]["manual_links"] == "https://t.me/+private_invite"  # missing field is not a clear
        client.post("/groups/-3/links", data={"manual_links": " ", "csrf_token": csrf})
        assert _rows(db)[BASIC]["manual_links"] is None


def _seed_export(db):
    asyncio.run(db.sync_group(MEGA, "超级群", "pubgroup", T0))
    asyncio.run(db.set_group_manual_links(MEGA, "@owner +AbCd"))
    asyncio.run(db.save_group_rejoin_info(
        MEGA, T0 + 1, about="简介", about_links="https://t.me/a", linked_chat="https://t.me/ch", admins="群主 @owner1",
    ))
    asyncio.run(db.save_group_rejoin_info(MEGA, T0 + 2, about="简介2", about_links="", error="admins: X"))
    asyncio.run(db.sync_group(BROADCAST, "=HYPERLINK(\"http://evil\",\"群\")", None, T0))
    asyncio.run(db.save_group_rejoin_info(BROADCAST, T0, about="\n=1+1\n第二行", about_links="", admins=" @x 管理"))
    asyncio.run(db.toggle_group(BASIC, False))


def _at(ts):
    return datetime.fromtimestamp(ts, TZ).isoformat(timespec="seconds")


def test_export_carries_every_field_into_its_column(env, tmp_path):
    db, _b, _clock = env
    _seed_export(db)
    app = create_app(_config(str(tmp_path / "t.db")), db)
    with TestClient(app) as client:
        _login(client)
        response = client.get("/groups/export")
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/csv")
    assert response.headers["cache-control"] == "private, no-store"
    assert response.text.startswith(BOM)
    rows = {r["group_id"]: r for r in csv.DictReader(io.StringIO(response.text[len(BOM):]))}
    assert rows[str(MEGA)] == {
        "群名": "超级群", "group_id": str(MEGA), "监控状态": "启用",
        "公开链接": "https://t.me/pubgroup", "公开链接更新时间": _at(T0), "手动链接": "@owner +AbCd",
        "绑定频道/群": "https://t.me/ch", "简介里的链接": "", "群简介": "简介2", "简介更新时间": _at(T0 + 2),
        "管理员": "群主 @owner1", "管理员更新时间": _at(T0 + 1), "最近检查时间": _at(T0 + 2), "最近错误": "admins: X",
    }
    assert _at(T0).endswith("+08:00")
    # third-party text a spreadsheet could run as a formula is neutralized; the user's own links and ids are not
    assert rows[str(BROADCAST)]["群名"] == "'=HYPERLINK(\"http://evil\",\"群\")"
    assert rows[str(BROADCAST)]["群简介"] == "'\n=1+1\n第二行" and rows[str(BROADCAST)]["管理员"] == "' @x 管理"
    assert rows[str(BASIC)]["监控状态"] == "停用" and rows[str(BASIC)]["简介更新时间"] == ""
    assert set(rows) == {str(MEGA), str(BROADCAST), str(BASIC)}


def test_formula_guard_covers_leading_whitespace_and_control_chars():
    for text in ("=1", " =1", "\f=1", "\u3000@x", "\v-1", "\x0bA"):
        assert _cell("about", text, TZ) == "'" + text
    for text in ("普通简介", "https://t.me/a", ""):
        assert _cell("about", text, TZ) == text
    assert _cell("manual_links", "@owner", TZ) == "@owner"
    assert _cell("group_id", -100, TZ) == -100


def _run_export(tmp_path, *args, db_path=None, use_env=True):
    env = {k: v for k, v in os.environ.items() if k not in ("DB_PATH", "TZ")}
    env["LC_ALL"] = "C"
    if use_env:
        env.update(DB_PATH=str(db_path or tmp_path / "t.db"), TZ="Asia/Shanghai")
    return subprocess.run([sys.executable, str(REPO / "rejoin_export.py"), *args], cwd=tmp_path,
                          capture_output=True, env=env, timeout=60)


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_offline_export_is_read_only_atomic_and_private(env, tmp_path):
    db, _b, _clock = env
    _seed_export(db)
    asyncio.run(db.conn.execute(
        "INSERT INTO summary_tasks (scope, trigger, status) VALUES ('global', 'scheduled', 'running')"
    ))
    asyncio.run(db.conn.commit())
    expected = rejoin_csv(asyncio.run(db.get_group_rejoin_rows()), TZ)
    db_file = tmp_path / "t.db"
    before = _digest(db_file)
    out = tmp_path / "rejoin.csv"

    result = _run_export(tmp_path, str(out))
    assert result.returncode == 0, result.stderr.decode()
    assert out.read_bytes().decode("utf-8") == expected
    assert oct(out.stat().st_mode & 0o777) == "0o600"
    assert _digest(db_file) == before
    status = asyncio.run(db.conn.execute_fetchall("SELECT status FROM summary_tasks"))
    assert [r[0] for r in status] == ["running"]  # the live app's task state is untouched

    result = _run_export(tmp_path, str(out), db_path=tmp_path / "missing.db")
    assert result.returncode == 1 and "数据库不存在" in result.stderr.decode()
    assert out.read_bytes().decode("utf-8") == expected  # the previous export survives a failed run
    assert not (tmp_path / "missing.db").exists()
    assert _run_export(tmp_path).returncode == 2

    refused = _run_export(tmp_path, str(db_file) + "-wal")
    assert refused.returncode == 1 and "输出路径不能是数据库文件" in refused.stderr.decode()
    refused = _run_export(tmp_path, str(db_file))
    assert refused.returncode == 1 and _digest(db_file) == before
    assert not list(tmp_path.glob(".rejoin.csv.*.tmp"))  # no temporary file left behind

    (tmp_path / ".env").write_text(f"DB_PATH={db_file}\nTZ=Asia/Shanghai\n", encoding="utf-8")
    out.unlink()
    result = _run_export(tmp_path, str(out), use_env=False)  # settings come from ./.env like the app
    assert result.returncode == 0, result.stderr.decode()
    assert out.read_bytes().decode("utf-8") == expected


def test_offline_export_reads_a_database_from_before_this_feature(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.execute("CREATE TABLE monitored_groups (group_id INTEGER PRIMARY KEY, group_name TEXT, is_active INTEGER)")
    old.execute("INSERT INTO monitored_groups VALUES (-5, '老群', 1)")
    old.commit()
    old.close()
    rows = read_rows(str(path))
    assert rows[0]["group_name"] == "老群" and rows[0]["public_username"] is None and rows[0]["about"] is None


def test_migration_adds_columns_to_an_existing_database(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.execute("""CREATE TABLE monitored_groups (group_id INTEGER PRIMARY KEY, group_name TEXT NOT NULL,
                   is_active INTEGER NOT NULL DEFAULT 1, summary_cron TEXT DEFAULT NULL,
                   added_at INTEGER NOT NULL DEFAULT (strftime('%s', 'now')))""")
    old.execute("INSERT INTO monitored_groups (group_id, group_name, is_active) VALUES (-5, '老群', 0)")
    old.commit()
    old.close()

    db = Database(str(path))
    asyncio.run(db.connect())
    try:
        row = {r["group_id"]: r for r in asyncio.run(db.get_group_rejoin_rows())}[-5]
        assert (row["group_name"], row["is_active"]) == ("老群", 0)
        assert row["public_username"] is None and row["synced_at"] is None and row["checked_at"] is None
    finally:
        asyncio.run(db.close())
