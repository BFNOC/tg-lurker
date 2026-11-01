from __future__ import annotations

import asyncio
import os
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from telethon.errors import ChatForwardsRestrictedError
from telethon.tl.types import MessageMediaDocument, MessageMediaWebPage, WebPageEmpty

from bot import Bot
from config import Config
from database import Database, parse_clock_times
from dedup import DedupEngine
from web import create_app
from web.auth import CSRF_COOKIE

TZ = ZoneInfo("Asia/Shanghai")


def _config(db_path: str) -> Config:
    return Config(
        api_id=1,
        api_hash="hash",
        owner_id=1,
        llm_base_url="https://example.test/v1",
        llm_api_key="sk-test",
        db_path=db_path,
        session_path="./data/test.session",
        web_password="secret",
    )


class FakeClient:
    def __init__(self, restricted: bool = False):
        self.restricted = restricted
        self.forwarded = []
        self.sent = []

    async def forward_messages(self, entity, message):
        if self.restricted:
            raise ChatForwardsRestrictedError(request=None)
        self.forwarded.append((entity, message.id))
        return SimpleNamespace(id=999)

    async def download_media(self, message, file):
        assert os.path.basename(file) == "video.mp4"
        with open(file, "wb") as f:
            f.write(b"x" * 10)
        return file

    async def send_file(self, entity, path, **kwargs):
        assert os.path.getsize(path) == 10 and kwargs["parse_mode"] is None
        self.sent.append((entity, kwargs["caption"]))


def _video(
    hour: int, minute: int, size_mb: float = 10, mime: str = "video/mp4", gif=None, sticker=None, msg_id=42, text="今晚"
):
    return SimpleNamespace(
        id=msg_id,
        chat_id=-100,
        sender_id=7,
        date=datetime(2026, 10, 31, hour, minute, tzinfo=TZ),
        file=SimpleNamespace(size=int(size_mb * 1048576), mime_type=mime),
        gif=gif,
        sticker=sticker,
        raw_text=text,
        media=MessageMediaDocument(),
        document=SimpleNamespace(attributes=[]),
    )


@pytest.fixture
def env(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    asyncio.run(db.connect())
    asyncio.run(db.upsert_group(-100, "群100"))
    bot = Bot(_config(str(tmp_path / "t.db")), db, DedupEngine())
    bot._client = FakeClient()
    yield db, bot
    asyncio.run(db.close())


def test_parse_clock_times_accepts_user_format_and_rejects_garbage():
    assert parse_clock_times("19.30，21.00，23.00，24.00，01.00") == [0, 60, 1170, 1260, 1380]
    assert parse_clock_times(" 19:30\n21：00 ") == [1170, 1260]
    assert parse_clock_times("") == []
    for bad in ("25:00", "24:30", "7", "19:5", "abc"):
        with pytest.raises(ValueError):
            parse_clock_times(bad)


def test_video_config_round_trips_every_field(env):
    db, bot = env
    assert asyncio.run(db.get_group_video_configs())[-100] == {
        "enabled": False, "times": [], "times_raw": "", "window_minutes": 15, "max_mb": 2048,
    }
    assert asyncio.run(db.update_group_video_config(-100, True, "21.00, 19.30", 10, 500))
    asyncio.run(bot._reload_video_configs())
    assert bot._video_configs[-100] == {
        "enabled": True, "times": [1170, 1260], "times_raw": "19:30, 21:00", "window_minutes": 10, "max_mb": 500,
    }
    assert not asyncio.run(db.update_group_video_config(-999, True, "", 10, 500))
    with pytest.raises(ValueError):
        asyncio.run(db.update_group_video_config(-100, True, "26:00", 10, 500))


def test_skip_reason_windows_cross_midnight_and_size_cap(env):
    _db, bot = env
    cfg = {"times": [0, 1435], "times_raw": "00:00, 23:55", "window_minutes": 10, "max_mb": 100}
    assert bot._video_skip_reason(_video(0, 5), cfg) is None
    assert bot._video_skip_reason(_video(23, 59), cfg) is None
    assert bot._video_skip_reason(_video(0, 3), cfg) is None
    assert "outside" in bot._video_skip_reason(_video(0, 10), cfg)
    assert "outside" in bot._video_skip_reason(_video(20, 0), cfg)
    assert "limit" in bot._video_skip_reason(_video(0, 5, size_mb=101), cfg)
    assert bot._video_skip_reason(_video(20, 0), {**cfg, "times": []}) is None


def test_is_video_excludes_gif_sticker_and_non_video():
    assert Bot._is_video(_video(0, 0))
    assert not Bot._is_video(_video(0, 0, gif=object()))
    assert not Bot._is_video(_video(0, 0, mime="video/webm", sticker=object()))
    assert not Bot._is_video(_video(0, 0, mime="image/jpeg"))
    assert not Bot._is_video(SimpleNamespace(media=MessageMediaDocument(), file=None, gif=None, sticker=None))
    preview = _video(0, 0)
    preview.media = MessageMediaWebPage(webpage=WebPageEmpty(id=1))
    assert not Bot._is_video(preview)


def test_archive_forwards_or_falls_back_to_reupload(env):
    _db, bot = env
    cfg = {"times": [1170], "times_raw": "19:30", "window_minutes": 10, "max_mb": 2048}

    asyncio.run(bot._archive_video(_video(19, 35), "群100", cfg))
    asyncio.run(bot._archive_video(_video(19, 35), "群100", cfg))
    asyncio.run(bot._archive_video(_video(19, 45, msg_id=43), "群100", cfg))
    assert bot._client.forwarded == [("me", 42)]

    bot._client = FakeClient(restricted=True)
    asyncio.run(bot._archive_video(_video(19, 35, msg_id=44), "群100", cfg))
    asyncio.run(bot._archive_video(_video(19, 35, msg_id=45, text="长" * 2000), "群100", cfg))
    assert bot._client.sent[0] == ("me", "群100 · 2026-10-31 19:35\n今晚")
    assert len(bot._client.sent[1][1]) == 1000
    assert asyncio.run(_db.is_video_archived(-100, 45))


def test_video_burst_forwards_one_at_a_time(env):
    _db, bot = env
    cfg = {"times": [], "times_raw": "", "window_minutes": 10, "max_mb": 2048}
    active = peak = 0

    async def forward(entity, message):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        return SimpleNamespace(id=999)

    bot._client.forward_messages = forward

    async def burst():
        await asyncio.gather(*(bot._archive_video(_video(19, 35, msg_id=i), "群100", cfg) for i in range(5)))

    asyncio.run(burst())
    assert peak == 1


def test_poll_recovers_dropped_video_without_duplicating_pushed_ones(env):
    _db, bot = env
    bot._running = True
    bot._video_configs = {-100: {"enabled": True, "times": [], "times_raw": "", "window_minutes": 10, "max_mb": 2048}}
    history = [SimpleNamespace(id=40, chat_id=-100, media=None)]
    calls = []

    async def get_messages(gid, limit, min_id=0, reverse=False):
        calls.append((gid, min_id, reverse))
        return [m for m in history if m.id > min_id][:limit] if reverse else history[-1:]

    bot._client.get_messages = get_messages
    cursors = {}

    async def run():
        await bot._poll_videos(cursors)  # baseline only
        assert cursors == {-100: 40}
        pushed, dropped, text = _video(19, 35, msg_id=43), _video(19, 35, msg_id=42), _video(19, 35, msg_id=44)
        text.media = None
        bot._schedule_video(pushed, "群100", bot._video_configs[-100])
        history.extend([dropped, pushed, text])
        await bot._poll_videos(cursors)
        await asyncio.gather(*bot._video_tasks)

    asyncio.run(run())
    assert calls[-1] == (-100, 40, True)
    assert cursors == {-100: 44}
    assert sorted(bot._client.forwarded) == [("me", 42), ("me", 43)]


def test_poll_cursor_pages_backlog_and_holds_on_error(env):
    _db, bot = env
    bot._running = True
    bot._video_configs = {-100: {"enabled": True, "times": [], "times_raw": "", "window_minutes": 10, "max_mb": 2048}}
    history = [SimpleNamespace(id=i, chat_id=-100, media=None) for i in range(1, 401)]
    fail = False

    async def get_messages(gid, limit, min_id=0, reverse=False):
        if fail:
            raise ConnectionError("down")
        return [m for m in history if m.id > min_id][:limit]

    bot._client.get_messages = get_messages
    cursors = {-100: 0}
    asyncio.run(bot._poll_videos(cursors))
    assert cursors == {-100: 300}
    fail = True
    asyncio.run(bot._poll_videos(cursors))
    assert cursors == {-100: 300}
    fail = False
    asyncio.run(bot._poll_videos(cursors))
    assert cursors == {-100: 400}


def test_seen_eviction_keeps_in_flight_videos(env, monkeypatch):
    _db, bot = env
    bot._running = True
    monkeypatch.setattr("bot.VIDEO_SEEN_MAX", 1)
    cfg = {"times": [], "times_raw": "", "window_minutes": 10, "max_mb": 2048}

    async def run():
        assert bot._schedule_video(_video(19, 35, msg_id=1), "群100", cfg)
        assert bot._schedule_video(_video(19, 35, msg_id=2), "群100", cfg)
        assert not bot._schedule_video(_video(19, 35, msg_id=1), "群100", cfg)  # still in flight, not evicted
        await asyncio.gather(*bot._video_tasks)
        assert bot._schedule_video(_video(19, 35, msg_id=3), "群100", cfg)
        assert (-100, 1) not in bot._video_seen
        await asyncio.gather(*bot._video_tasks)

    asyncio.run(run())
    assert sorted(bot._client.forwarded) == [("me", 1), ("me", 2), ("me", 3)]


def test_archive_skips_blocked_sender(env):
    db, bot = env
    asyncio.run(db.block_sender(7, "ad"))
    asyncio.run(bot._archive_video(_video(19, 35), "群100", {"times": [], "times_raw": "", "window_minutes": 10, "max_mb": 2048}))
    assert bot._client.forwarded == []


def test_group_video_route_requires_csrf_and_saves(env, tmp_path):
    db, _bot = env
    app = create_app(_config(str(tmp_path / "t.db")), db)
    with TestClient(app) as client:
        client.post("/login", data={"password": "secret"}, follow_redirects=False)
        csrf = client.cookies.get(CSRF_COOKIE, "")
        form = {
            "video_save_enabled": "1",
            "video_save_times": "19.30，24.00",
            "video_save_window_minutes": "10",
            "video_save_max_mb": "",
        }

        assert client.post("/groups/-100/videos", data=form).status_code == 403

        response = client.post("/groups/-100/videos", data={**form, "csrf_token": csrf})
        assert response.status_code == 200
        assert "00:00, 19:30 后 10 分钟" in response.text
        cfg = asyncio.run(db.get_group_video_configs())[-100]
        assert cfg["enabled"] and cfg["times"] == [0, 1170] and cfg["max_mb"] == 2048

        response = client.post("/groups/-100/videos", data={**form, "video_save_times": "25:00", "csrf_token": csrf})
        assert "无效时间" in response.text
        assert asyncio.run(db.get_group_video_configs())[-100]["times"] == [0, 1170]
