"""Video-archive groups that become unreachable (banned, deleted, kicked) are detected, announced once, and recovered."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from telethon.errors import ChannelPrivateError

from bot import VIDEO_LOST_AFTER, Bot
from database import Database
from dedup import DedupEngine
from tests.test_unsummarized_delete import _login
from tests.test_video_archive import _config
from web import create_app

GID = -100
CFG = {"enabled": True, "times": [], "times_raw": "", "window_minutes": 10, "max_mb": 2048}


class Client:
    """get_messages fails with whatever `error` holds, else returns an empty page."""

    def __init__(self):
        self.error: Exception | None = None

    async def get_messages(self, gid, limit, min_id=0, reverse=False):
        if self.error:
            raise self.error
        return [SimpleNamespace(id=10, chat_id=gid, media=None)] if not reverse else []


def _bot(db: Database, path: str, pushes: list[str]) -> Bot:
    bot = Bot(_config(path), db, DedupEngine())
    bot._client = Client()
    bot._video_configs = {GID: dict(CFG)}

    async def push(text: str) -> None:
        pushes.append(text)

    bot.set_alert_callback(push)
    return bot


@pytest.fixture
def env(tmp_path):
    path = str(tmp_path / "t.db")
    db = Database(path)
    asyncio.run(db.connect())
    asyncio.run(db.sync_group(GID, "视频群", "oldvideos", 1_800_000_000))
    asyncio.run(db.set_group_manual_links(GID, "https://t.me/+backup"))
    pushes: list[str] = []
    yield db, _bot(db, path, pushes), pushes, path
    asyncio.run(db.close())


def _poll(bot: Bot, cursors: dict, times: int = 1) -> None:
    async def run():
        for _ in range(times):
            await bot._poll_videos(cursors)

    asyncio.run(run())


def _alerts(db: Database) -> list[str]:
    return [a["keywords"] for a in asyncio.run(db.get_alerts())]


def test_consecutive_access_failures_mark_group_unreachable_once(env):
    db, bot, pushes, _ = env
    cursors = {GID: 10}
    bot._client.error = ChannelPrivateError(request=None)

    _poll(bot, cursors, VIDEO_LOST_AFTER - 1)
    assert pushes == [] and _alerts(db) == []
    assert asyncio.run(db.get_video_lost_groups()) == {}

    _poll(bot, cursors)
    assert len(pushes) == 1
    assert "视频存档群打不开了：视频群（-100）" in pushes[0]
    assert "ChannelPrivateError" in pushes[0]
    assert "https://t.me/oldvideos" in pushes[0] and "https://t.me/+backup" in pushes[0]
    assert _alerts(db) == ["群打不开了"]
    assert GID in asyncio.run(db.get_video_lost_groups())

    _poll(bot, cursors, 10)
    assert len(pushes) == 1 and _alerts(db) == ["群打不开了"]
    assert cursors == {GID: 10}  # the cursor holds, so videos still readable after recovery are not skipped


def test_network_errors_do_not_count_and_success_resets(env):
    db, bot, pushes, _ = env
    cursors = {GID: 10}
    bot._client.error = ConnectionError("down")
    _poll(bot, cursors, 5)
    bot._client.error = ChannelPrivateError(request=None)
    _poll(bot, cursors, VIDEO_LOST_AFTER - 1)
    bot._client.error = None
    _poll(bot, cursors)
    bot._client.error = ChannelPrivateError(request=None)
    _poll(bot, cursors, VIDEO_LOST_AFTER - 1)

    assert pushes == [] and _alerts(db) == []
    assert asyncio.run(db.get_video_lost_groups()) == {}


def test_recovery_is_announced_and_clears_the_mark(env):
    db, bot, pushes, _ = env
    cursors = {GID: 10}
    bot._client.error = ChannelPrivateError(request=None)
    _poll(bot, cursors, VIDEO_LOST_AFTER)
    bot._client.error = None
    _poll(bot, cursors, 2)

    assert len(pushes) == 2
    assert "视频存档群恢复访问：视频群（-100）" in pushes[1]
    assert _alerts(db) == ["群已恢复", "群打不开了"]
    assert asyncio.run(db.get_video_lost_groups()) == {}


def test_restart_does_not_announce_again_but_announces_recovery(env):
    db, bot, pushes, path = env
    cursors = {GID: 10}
    bot._client.error = ChannelPrivateError(request=None)
    _poll(bot, cursors, VIDEO_LOST_AFTER)
    assert len(pushes) == 1

    restarted_pushes: list[str] = []
    restarted = _bot(db, path, restarted_pushes)
    restarted._client.error = ChannelPrivateError(request=None)
    fresh_cursors: dict[int, int] = {}  # cursors are in memory, so a restart re-baselines
    _poll(restarted, fresh_cursors, VIDEO_LOST_AFTER * 2)
    assert restarted_pushes == []

    restarted._client.error = None
    _poll(restarted, fresh_cursors)
    assert len(restarted_pushes) == 1 and "恢复访问" in restarted_pushes[0]
    assert asyncio.run(db.get_video_lost_groups()) == {}


def test_failed_push_is_retried_on_next_poll(env):
    db, bot, pushes, _ = env
    attempts = []

    async def flaky(text: str) -> None:
        attempts.append(text)
        if len(attempts) == 1:
            raise ConnectionError("push down")
        pushes.append(text)

    bot.set_alert_callback(flaky)
    cursors = {GID: 10}
    bot._client.error = ChannelPrivateError(request=None)
    _poll(bot, cursors, VIDEO_LOST_AFTER)
    assert pushes == [] and _alerts(db) == ["群打不开了"]

    _poll(bot, cursors)
    assert len(attempts) == 2 and len(pushes) == 1 and "打不开了" in pushes[0]


def test_switching_archive_off_clears_the_mark_without_notice(env):
    db, bot, pushes, _ = env
    cursors = {GID: 10}
    bot._client.error = ChannelPrivateError(request=None)
    _poll(bot, cursors, VIDEO_LOST_AFTER)
    bot._video_configs[GID]["enabled"] = False
    _poll(bot, cursors)

    assert len(pushes) == 1
    assert asyncio.run(db.get_video_lost_groups()) == {}


def test_groups_page_shows_unreachable_badge(env, tmp_path):
    db, _bot_unused, _pushes, path = env
    asyncio.run(db.update_group_video_config(GID, True, "", 10, 2048))
    asyncio.run(db.set_group_video_lost(GID, 1_800_000_000))
    with TestClient(create_app(_config(path), db)) as client:
        _login(client)
        response = client.get("/groups")
    assert response.status_code == 200
    assert '<span class="badge badge-bad">打不开了 · ' in response.text
