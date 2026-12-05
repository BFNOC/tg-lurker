"""Dashboard 14-day message trend and the sidebar unread-alert count."""

from __future__ import annotations

import asyncio

from fastapi.testclient import TestClient

from database import Database
from tests.test_unsummarized_delete import _insert_message, _login, _make_config
from web import create_app
from web.routes import TREND_DAYS, _message_trend


def test_message_trend_counts_raw_messages_and_falls_back_to_summary_counts(tmp_path):
    async def run():
        db = Database(str(tmp_path / "t.db"))
        await db.connect()
        try:
            await _insert_message(db, "2026-06-20", 1)
            await _insert_message(db, "2026-06-20", 2)
            await _insert_message(db, "2026-06-19", 3)
            # Raw messages and their summary both present: counted once.
            await db.insert_summary("2026-06-19", -100, "群", 1, "text")
            # Raw messages purged: only the auto summary remembers the count.
            await db.insert_summary("2026-06-10", -100, "群", 5, "text")
            # Manual summaries are not daily totals.
            await db.insert_summary("2026-06-11", -100, "群", 9, "text", biz_period="manual_1")
            # Outside the window.
            await _insert_message(db, "2026-06-06", 4)
            return await _message_trend(db, "2026-06-20")
        finally:
            await db.close()

    trend = asyncio.run(run())

    assert len(trend) == TREND_DAYS
    assert trend[0]["day"] == "06-07" and trend[-1]["day"] == "06-20"
    counts = {d["day"]: d["n"] for d in trend}
    assert counts["06-20"] == 2
    assert counts["06-19"] == 1
    assert counts["06-10"] == 5
    assert counts["06-11"] == 0
    assert sum(counts.values()) == 8
    heights = {d["day"]: d["h"] for d in trend}
    assert heights["06-10"] == 100 and heights["06-20"] == 40
    assert [d["hot"] for d in trend] == [False] * (TREND_DAYS - 4) + [True] * 4


def test_sidebar_and_dashboard_show_unread_alerts(tmp_path):
    db_path = str(tmp_path / "messages.db")
    db = Database(db_path)
    asyncio.run(db.connect())
    asyncio.run(db.insert_alert(-100, "告警群", 1, "张三", "急", "出事了"))
    asyncio.run(db.insert_alert(-100, "告警群", 1, "张三", "急", "又出事了"))
    try:
        with TestClient(create_app(_make_config(db_path), db)) as client:
            _login(client)
            response = client.get("/groups")
            assert response.status_code == 200
            assert '<span class="count" title="未读告警">2</span>' in response.text

            response = client.get("/dashboard")
            assert response.status_code == 200
            assert "告警群" in response.text
            assert "未读告警" in response.text
            assert "近 14 天消息数" in response.text
    finally:
        asyncio.run(db.close())
