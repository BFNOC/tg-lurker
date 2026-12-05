"""Video-archive groups that become unreachable (banned, deleted, kicked) are detected, announced once, and recovered."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from telethon.errors import ChannelPrivateError, FloodPremiumWaitError

from bot import VIDEO_LOST_AFTER, VIDEO_NOTICE_MAX, Bot
from database import Database
from dedup import DedupEngine
from tests.test_unsummarized_delete import _login
from tests.test_video_archive import _config
from web import create_app

GID = -100
CFG = {"enabled": True, "times": [], "times_raw": "", "window_minutes": 10, "max_mb": 2048}


QUIET = SimpleNamespace(restricted=False, restriction_reason=None, left=False)
BANNED = SimpleNamespace(  # what Telegram returned for a real banned group in the field
    restricted=True,
    restriction_reason=[SimpleNamespace(
        platform="all", reason="terms",
        text="This group can’t be displayed because it violated Telegram's Terms of Service.",
    )],
    left=False,
)
BANNED_OTHER = SimpleNamespace(  # banned everywhere, but not for the Terms of Service: handled like any unreachable group
    restricted=True,
    restriction_reason=[SimpleNamespace(platform="all", reason="copyright", text="unavailable due to copyright")],
    left=False,
)


class Client:
    """get_messages fails with whatever `error` holds, else returns an empty page; records each call.

    get_entity returns `entity`, a quiet group unless a test swaps in a banned one.
    """

    def __init__(self):
        self.error: Exception | None = None
        self.calls: list[tuple[int, int, bool]] = []
        self.before_raise = None
        self.entity = QUIET

    async def get_entity(self, gid):
        return self.entity

    async def get_messages(self, gid, limit, min_id=0, reverse=False):
        self.calls.append((gid, min_id, reverse))
        if self.error:
            if self.before_raise:
                self.before_raise()
            raise self.error
        return [SimpleNamespace(id=10, chat_id=gid, media=None)] if not reverse else []


class Pushes(list):
    """Owner push callback that records texts and the parse_mode they were sent with."""

    def __init__(self):
        super().__init__()
        self.parse_modes = []
        self.fail = 0  # fail this many next attempts

    async def __call__(self, text: str, **kwargs) -> None:
        if self.fail:
            self.fail -= 1
            raise ConnectionError("push down")
        self.parse_modes.append(kwargs.get("parse_mode", "default"))
        self.append(text)


def _bot(db: Database, path: str, pushes: Pushes) -> Bot:
    bot = Bot(_config(path), db, DedupEngine())
    bot._client = Client()
    bot._video_configs = {GID: dict(CFG)}
    bot.set_alert_callback(pushes)
    return bot


@pytest.fixture
def env(tmp_path):
    path = str(tmp_path / "t.db")
    db = Database(path)
    asyncio.run(db.connect())
    asyncio.run(db.sync_group(GID, "视频群", "oldvideos", 1_800_000_000))
    asyncio.run(db.set_group_manual_links(GID, "https://t.me/+backup"))
    pushes = Pushes()
    yield db, _bot(db, path, pushes), pushes, path
    asyncio.run(db.close())


def _poll(bot: Bot, cursors: dict, times: int = 1) -> None:
    async def run():
        for _ in range(times):
            await bot._poll_videos(cursors)

    asyncio.run(run())


def _alerts(db: Database) -> list[str]:
    return [a["keywords"] for a in asyncio.run(db.get_alerts())]


def _lose(bot: Bot, cursors: dict) -> None:
    bot._client.error = ChannelPrivateError(request=None)
    _poll(bot, cursors, VIDEO_LOST_AFTER)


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
    assert pushes.parse_modes == [None]  # plain text, links are not rewritten by markdown
    assert _alerts(db) == ["群打不开了"]
    since, saved_cursor = asyncio.run(db.get_video_lost_groups())[GID]
    assert saved_cursor == 10

    _poll(bot, cursors, 10)
    assert len(pushes) == 1 and _alerts(db) == ["群打不开了"]
    assert cursors == {GID: 10}  # the cursor holds, so videos still readable after recovery are not skipped


def test_network_flood_errors_do_not_count_and_success_resets(env):
    db, bot, pushes, _ = env
    cursors = {GID: 10}
    bot._client.error = ConnectionError("down")
    _poll(bot, cursors, 5)
    bot._client.error = FloodPremiumWaitError(request=None, capture=30)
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
    _lose(bot, cursors)
    bot._client.error = None
    _poll(bot, cursors, 2)

    assert len(pushes) == 2
    assert "视频存档群恢复访问：视频群（-100）" in pushes[1]
    assert _alerts(db) == ["群已恢复", "群打不开了"]
    assert asyncio.run(db.get_video_lost_groups()) == {}


def test_restart_resumes_from_saved_cursor_without_announcing_again(env):
    db, bot, pushes, path = env
    _lose(bot, {GID: 10})
    assert len(pushes) == 1

    restarted_pushes = Pushes()
    restarted = _bot(db, path, restarted_pushes)
    restarted._client.error = ChannelPrivateError(request=None)
    fresh_cursors: dict[int, int] = {}  # the worker's cursors are in memory and start empty after a restart
    _poll(restarted, fresh_cursors, VIDEO_LOST_AFTER * 2)
    assert restarted_pushes == []

    restarted._client.error = None
    _poll(restarted, fresh_cursors)
    assert restarted._client.calls[-1] == (GID, 10, True)  # read on from the saved cursor, not a new baseline
    assert len(restarted_pushes) == 1 and "恢复访问" in restarted_pushes[0]
    assert asyncio.run(db.get_video_lost_groups()) == {}


def test_failed_push_is_retried_next_poll_and_survives_restart(env):
    db, bot, pushes, path = env
    pushes.fail = 2
    cursors = {GID: 10}
    _lose(bot, cursors)
    assert pushes == [] and _alerts(db) == ["群打不开了"]
    _poll(bot, cursors)  # retried, fails again
    assert pushes == []

    restarted_pushes = Pushes()
    restarted = _bot(db, path, restarted_pushes)
    restarted._client.error = ChannelPrivateError(request=None)
    _poll(restarted, {})
    assert len(restarted_pushes) == 1 and "打不开了" in restarted_pushes[0]
    assert _alerts(db) == ["群打不开了"]


def test_overlong_notice_is_cut_for_telegram_but_kept_whole_on_alerts_page(env):
    db, bot, pushes, _ = env
    asyncio.run(db.set_group_manual_links(GID, "https://t.me/+x" * 600))
    _lose(bot, {GID: 10})

    assert len(pushes) == 1 and len(pushes[0]) <= VIDEO_NOTICE_MAX
    assert pushes[0].endswith("（完整找回线索见群组页）")
    assert len(asyncio.run(db.get_alerts())[0]["message_text"]) > VIDEO_NOTICE_MAX


def test_switching_archive_off_clears_the_mark_and_pending_notice(env):
    db, bot, pushes, path = env
    pushes.fail = 1
    cursors = {GID: 10}
    _lose(bot, cursors)
    assert pushes == []
    bot._video_configs[GID]["enabled"] = False
    _poll(bot, cursors)

    assert pushes == []
    assert asyncio.run(db.get_video_lost_groups()) == {}
    restarted_pushes = Pushes()
    _poll(_bot(db, path, restarted_pushes), {})
    assert restarted_pushes == []  # the dropped notice is not resurrected from storage either


def test_archive_switched_off_during_the_deciding_read_is_not_marked(env):
    db, bot, pushes, _ = env
    cursors = {GID: 10}
    bot._client.error = ChannelPrivateError(request=None)
    _poll(bot, cursors, VIDEO_LOST_AFTER - 1)
    bot._client.before_raise = lambda: bot._video_configs[GID].update(enabled=False)
    _poll(bot, cursors)

    assert pushes == [] and _alerts(db) == []
    assert asyncio.run(db.get_video_lost_groups()) == {}


def test_failures_after_the_mark_are_logged_sampled_from_the_first(env, caplog):
    _db, bot, _pushes, _ = env
    cursors = {GID: 10}
    _lose(bot, cursors)
    with caplog.at_level(logging.WARNING, logger="bot"):
        _poll(bot, cursors, 10)
    sampled = [r.getMessage() for r in caplog.records if "still failing" in r.getMessage()]
    assert len(sampled) == 2 and "failure#1:" in sampled[0] and "failure#10:" in sampled[1]


def test_groups_page_shows_unreachable_badge(env):
    db, _bot_unused, _pushes, path = env
    asyncio.run(db.update_group_video_config(GID, True, "", 10, 2048))
    asyncio.run(db.set_group_video_lost(GID, 1_800_000_000, 10))
    with TestClient(create_app(_config(path), db)) as client:
        _login(client)
        response = client.get("/groups")
    assert response.status_code == 200
    assert '<span class="badge badge-bad">打不开了 · ' in response.text


def test_group_banned_everywhere_with_empty_history_is_marked_unreachable(env):
    db, bot, pushes, _ = env
    cursors = {GID: 10}
    bot._client.entity = BANNED_OTHER
    _poll(bot, cursors, VIDEO_LOST_AFTER - 1)
    assert pushes == []
    _poll(bot, cursors)

    assert len(pushes) == 1
    assert "GroupUnavailable: copyright: unavailable due to copyright" in pushes[0]
    assert _alerts(db) == ["群打不开了"]

    bot._client.entity = QUIET  # unbanned: an empty page from a normal group is just a quiet group
    _poll(bot, cursors)
    assert len(pushes) == 2 and "恢复访问" in pushes[1]


def test_banned_group_is_caught_at_baseline_too(env):
    _db, bot, pushes, _ = env
    bot._client.entity = BANNED

    async def empty_history(gid, limit, min_id=0, reverse=False):
        return []

    bot._client.get_messages = empty_history
    _poll(bot, {}, VIDEO_LOST_AFTER)
    assert len(pushes) == 1 and "GroupUnavailable" in pushes[0]


def test_quiet_left_and_platform_only_restricted_groups(env):
    _db, bot, pushes, _ = env
    cursors = {GID: 10}
    _poll(bot, cursors, VIDEO_LOST_AFTER * 2)  # quiet group: empty pages, unrestricted entity
    bot._client.entity = SimpleNamespace(
        restricted=True, left=False,
        restriction_reason=[SimpleNamespace(platform="ios", reason="porn", text="hidden on iOS")],
    )
    _poll(bot, cursors, VIDEO_LOST_AFTER * 2)
    assert pushes == []

    bot._client.entity = SimpleNamespace(restricted=False, restriction_reason=None, left=True)
    _poll(bot, cursors, VIDEO_LOST_AFTER)
    assert len(pushes) == 1 and "no longer a member" in pushes[0]


def _archive_enabled(db: Database) -> bool:
    return asyncio.run(db.get_group_video_configs())[GID]["enabled"]


def test_terms_banned_group_gets_its_archive_closed_after_one_notice(env):
    db, bot, pushes, _ = env
    asyncio.run(db.update_group_video_config(GID, True, "", 10, 2048))
    cursors = {GID: 10}
    bot._client.entity = BANNED
    _poll(bot, cursors, VIDEO_LOST_AFTER - 1)
    assert pushes == [] and _archive_enabled(db)
    _poll(bot, cursors)

    assert len(pushes) == 1
    assert "GroupUnavailable: terms: This group can’t be displayed" in pushes[0]
    assert "https://t.me/oldvideos" in pushes[0] and "已自动关闭这个群的视频存档" in pushes[0]
    assert _alerts(db) == ["群被封，已关闭视频存档"]
    assert not _archive_enabled(db) and not bot._video_configs[GID]["enabled"]

    reads = len(bot._client.calls)
    _poll(bot, cursors, 5)
    assert len(bot._client.calls) == reads  # polling stopped with the archive
    assert len(pushes) == 1 and cursors == {}
    assert asyncio.run(db.get_video_lost_groups()) == {}


def test_terms_close_notice_survives_a_failed_push(env):
    db, bot, pushes, _ = env
    asyncio.run(db.update_group_video_config(GID, True, "", 10, 2048))
    pushes.fail = 1
    bot._client.entity = BANNED
    cursors = {GID: 10}
    _poll(bot, cursors, VIDEO_LOST_AFTER)
    assert pushes == [] and not _archive_enabled(db)
    _poll(bot, cursors)  # archive is off, yet its close notice is still delivered
    assert len(pushes) == 1 and "已自动关闭这个群的视频存档" in pushes[0]


def test_group_already_marked_unreachable_is_closed_with_a_short_notice(env):
    db, bot, pushes, _ = env
    asyncio.run(db.update_group_video_config(GID, True, "", 10, 2048))
    asyncio.run(db.set_group_video_lost(GID, 1_800_000_000, 10))  # marked by an earlier version, notice already sent
    bot._client.entity = BANNED
    _poll(bot, {}, 1)

    assert len(pushes) == 1
    assert pushes[0].startswith("🚫 视频存档群因违反 Telegram 服务条款被封：视频群（-100）")
    assert not _archive_enabled(db)
    _poll(bot, {}, 1)
    assert asyncio.run(db.get_video_lost_groups()) == {}
