"""Dashboard 14-day message trend, failed-summary todos and the sidebar unread-alert count."""

from __future__ import annotations

import asyncio
from datetime import date, timedelta

from fastapi.testclient import TestClient

from database import Database
from tests.test_unsummarized_delete import _csrf, _insert_message, _login, _make_config
from web import create_app
from web.routes import TREND_DAYS, _message_trend

_BADGE = '<span class="count" id="nav-unread-alerts" title="未读告警"'


async def _with_db(tmp_path, body):
    db = Database(str(tmp_path / "t.db"))
    await db.connect()
    try:
        return await body(db)
    finally:
        await db.close()


def test_message_trend_counts_raw_messages_and_falls_back_to_summary_counts(tmp_path):
    async def body(db):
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

    trend = asyncio.run(_with_db(tmp_path, body))

    assert len(trend) == TREND_DAYS
    assert trend[0]["day"] == "06-07" and trend[-1]["day"] == "06-20"
    counts = {d["day"]: d["n"] for d in trend}
    assert counts["06-20"] == 2
    assert counts["06-19"] == 1
    assert counts["06-10"] == 5
    assert counts["06-11"] == 0
    assert sum(counts.values()) == 8
    # A day without messages draws no bar.
    assert all(d["h"] == 0 for d in trend if d["n"] == 0)


def test_message_trend_keeps_first_day_when_later_summaries_exist(tmp_path):
    async def body(db):
        start = date(2026, 6, 7)
        for i in range(15):  # 06-07 .. 06-21: one more summary date than the window holds
            await db.insert_summary((start + timedelta(days=i)).isoformat(), -100, "群", 1, "text")
        return await _message_trend(db, "2026-06-20")

    trend = asyncio.run(_with_db(tmp_path, body))

    assert [d["n"] for d in trend] == [1] * TREND_DAYS


def test_failed_summary_scopes_lists_latest_unrecovered_scheduled_failures(tmp_path):
    async def body(db):
        async def task(scope, status, group_id=None):
            task_id = await db.start_summary_task(scope, "scheduled", group_id=group_id)
            await db.finish_summary_task(task_id, status, error=f"{scope} {status}")

        await task("global", "failed")
        await task("group:-100", "success", -100)  # another scope succeeding does not clear the global failure
        await task("group:-200", "failed", -200)
        await task("group:-200", "skipped", -200)  # skipping does not summarize the failed period
        await task("group:-300", "failed", -300)
        await task("group:-300", "success", -300)  # recovered
        await task("group:-400", "interrupted", -400)
        await task("manual", "failed")  # shown to the operator when triggered
        return await db.get_failed_summary_scopes()

    failed = asyncio.run(_with_db(tmp_path, body))

    assert sorted((t["scope"], t["status"]) for t in failed) == [
        ("global", "failed"),
        ("group:-200", "failed"),
        ("group:-400", "interrupted"),
    ]


def test_sidebar_and_dashboard_show_unread_alerts(tmp_path):
    db_path = str(tmp_path / "messages.db")
    db = Database(db_path)
    asyncio.run(db.connect())
    asyncio.run(db.insert_alert(-100, "告警群", 1, "张三", "急", "出事了"))
    asyncio.run(db.insert_alert(-100, "告警群", 1, "张三", "急", "又出事了"))
    task_id = asyncio.run(db.start_summary_task("global", "scheduled"))
    asyncio.run(db.finish_summary_task(task_id, "failed", error="boom"))
    try:
        with TestClient(create_app(_make_config(db_path), db)) as client:
            _login(client)
            response = client.get("/groups")
            assert response.status_code == 200
            assert _BADGE + ">2</span>" in response.text

            # A form POST that re-renders a full page keeps the badge.
            response = client.post("/settings", data={"csrf_token": _csrf(client)})
            assert response.status_code == 200
            assert _BADGE + ">2</span>" in response.text

            # HTMX requests never swap the sidebar, so the count is not loaded for them.
            response = client.get("/messages", headers={"HX-Request": "true"})
            assert _BADGE + " hidden>0</span>" in response.text

            response = client.get("/dashboard")
            assert response.status_code == 200
            assert "告警群" in response.text
            assert '<span class="badge badge-bad">未读告警</span>' in response.text
            assert "全局摘要没生成成功" in response.text
            assert "近 14 天消息数" in response.text

            # Marking one alert read updates the sidebar badge out of band; the last one hides it.
            alert_ids = [a["id"] for a in asyncio.run(db.get_alerts(is_read=False))]
            response = client.post(f"/alerts/{alert_ids[0]}/read", data={"csrf_token": _csrf(client)})
            assert 'id="nav-unread-alerts" title="未读告警" hx-swap-oob="true">1</span>' in response.text
            response = client.post(f"/alerts/{alert_ids[1]}/read", data={"csrf_token": _csrf(client)})
            assert 'id="nav-unread-alerts" title="未读告警" hx-swap-oob="true" hidden>0</span>' in response.text
    finally:
        asyncio.run(db.close())
