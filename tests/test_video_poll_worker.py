"""The video poll worker survives a request Telethon cancels on disconnect, but still stops when cancelled."""

from __future__ import annotations

import asyncio

import pytest

import bot as bot_module
from bot import Bot
from database import Database
from dedup import DedupEngine
from tests.test_video_archive import _config


@pytest.fixture
def worker_bot(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_module, "VIDEO_POLL_INTERVAL", 0)
    db = Database(str(tmp_path / "t.db"))
    asyncio.run(db.connect())
    yield Bot(_config(str(tmp_path / "t.db")), db, DedupEngine())
    asyncio.run(db.close())


def test_worker_keeps_polling_after_request_cancelled_by_disconnect(worker_bot):
    calls = 0

    async def poll(_cursors):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise asyncio.CancelledError  # what Telethon raises into an in-flight request on a clean disconnect
        worker_bot._running = False

    worker_bot._poll_videos = poll
    worker_bot._running = True
    asyncio.run(worker_bot._video_poll_worker())
    assert calls == 2


def test_worker_stops_when_its_task_is_cancelled(worker_bot):
    async def poll(_cursors):
        await asyncio.sleep(10)

    worker_bot._poll_videos = poll
    worker_bot._running = True

    async def run():
        task = asyncio.create_task(worker_bot._video_poll_worker())
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
