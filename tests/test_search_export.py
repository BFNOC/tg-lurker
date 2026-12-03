from __future__ import annotations

import asyncio
import json
import re
from contextlib import contextmanager
from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from config import Config
from database import Database
from web import create_app


def _make_config(db_path: str) -> Config:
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


@contextmanager
def _client(tmp_path):
    db_path = str(tmp_path / "messages.db")
    db = Database(db_path)
    asyncio.run(db.connect())
    for args in [
        (-100, "币圈群", 1, 11, "张三", "今天讨论比特币减半", "2026-06-18"),
        (-100, "币圈群", 2, 12, "李四", "减半之后会涨吗", "2026-06-19"),
        (-200, "闲聊群", 3, 13, "王五", "比特币 <script>alert(1)</script>", "2026-06-19"),
        (-200, "闲聊群", 4, 14, "赵六", "吃饭了吗", "2026-06-20"),
    ]:
        gid, gname, mid, sid, sname, text, day = args
        asyncio.run(db.insert_message(gid, gname, mid, sid, sname, text, 1_800_000_000 + mid, day))
    app = create_app(_make_config(db_path), db)
    try:
        with TestClient(app) as client:
            yield client, db
    finally:
        asyncio.run(db.close())


def _login(client: TestClient) -> None:
    response = client.post("/login", data={"password": "secret"}, follow_redirects=False)
    assert response.status_code == 303


def _ids(rows):
    return sorted(r["message_id"] for r in rows)


def test_search_fts_short_terms_and_filters(tmp_path):
    with _client(tmp_path) as (_client_, db):
        rows, total = asyncio.run(db.search_messages("比特币"))
        assert (_ids(rows), total) == ([1, 3], 2)
        rows, _ = asyncio.run(db.search_messages("减半"))
        assert _ids(rows) == [1, 2]
        rows, _ = asyncio.run(db.search_messages("比特币 减半"))
        assert _ids(rows) == [1]
        rows, _ = asyncio.run(db.search_messages("比特币 吃饭", any_term=True))
        assert _ids(rows) == [1, 3, 4]
        rows, _ = asyncio.run(db.search_messages("比特币", date_from="2026-06-19"))
        assert _ids(rows) == [3]
        rows, _ = asyncio.run(db.search_messages("比特币", group_id=-100))
        assert _ids(rows) == [1]
        rows, _ = asyncio.run(db.search_messages('"比特币 AND OR NEAR( * 100%_'))
        assert rows == []


def test_search_like_fallback_without_fts(tmp_path):
    with _client(tmp_path) as (_client_, db):
        db.fts_enabled = False
        rows, _ = asyncio.run(db.search_messages("比特币"))
        assert _ids(rows) == [1, 3]


def test_search_page_requires_auth_and_highlights_escaped(tmp_path):
    with _client(tmp_path) as (client, _db):
        response = client.get("/search?q=比特币", follow_redirects=False)
        assert response.status_code == 303
        _login(client)
        response = client.get("/search?q=比特币&group_id=-200")
        assert response.status_code == 200
        assert "<mark>比特币</mark>" in response.text
        assert "<script>alert(1)</script>" not in response.text
        assert "/messages?date=2026-06-19&amp;group_id=-200&amp;msg=3#m--200-3" in response.text
        response = client.get("/search?q=比特币&date_from=bad&group_id=x")
        assert response.status_code == 200


def test_messages_page_jumps_to_focused_message(tmp_path):
    with _client(tmp_path) as (client, _db):
        _login(client)
        response = client.get("/messages?date=2026-06-19&group_id=-200&msg=3")
        assert response.status_code == 200
        assert 'msg-focus" id="m--200-3"' in response.text
        assert "2026-06-18" in response.text


def test_messages_ordered_by_time_across_groups_and_focus_page_matches(tmp_path):
    with _client(tmp_path) as (_client_, db):
        # Group -300 has high message IDs but older messages; group -400's low-ID message is the newest.
        for mid, ts in [(900001, 100), (900002, 200), (900003, 300)]:
            asyncio.run(db.insert_message(-300, "大群", mid, 1, "甲", f"旧{mid}", 1_800_000_000 + ts, "2026-07-01"))
        asyncio.run(db.insert_message(-400, "小群", 5, 2, "乙", "最新", 1_800_000_000 + 400, "2026-07-01"))
        asyncio.run(db.insert_message(-400, "小群", 6, 2, "乙", "同秒", 1_800_000_000 + 300, "2026-07-01"))
        # Same second and same message ID in another group: only the row id breaks the tie (later insert first).
        asyncio.run(db.insert_message(-500, "丙群", 6, 3, "丙", "同秒同号", 1_800_000_000 + 300, "2026-07-01"))
        rows = asyncio.run(db.get_messages_by_date("2026-07-01"))
        assert [(r["group_id"], r["message_id"]) for r in rows] == [
            (-400, 5), (-300, 900003), (-500, 6), (-400, 6), (-300, 900002), (-300, 900001)
        ]
        for i, r in enumerate(rows):
            if r["message_id"] != 6:
                assert asyncio.run(db.get_message_page("2026-07-01", None, r["message_id"], 2)) == i // 2 + 1
        # The shared ID resolves to the newest row (index 2, page 1 of 3-per-page); the older one would be page 2.
        assert asyncio.run(db.get_message_page("2026-07-01", None, 6, 3)) == 1
        for gid in [-300, -400, -500]:
            rows = asyncio.run(db.get_messages_by_date("2026-07-01", gid))
            for i, r in enumerate(rows):
                assert asyncio.run(db.get_message_page("2026-07-01", gid, r["message_id"], 1)) == i + 1
        assert asyncio.run(db.get_message_page("2026-07-01", None, 12345, 2)) == 1


def test_messages_feed_auto_refreshes_only_on_todays_first_page(tmp_path):
    with _client(tmp_path) as (client, db):
        today = datetime.now(ZoneInfo(client.app.state.config.tz)).strftime("%Y-%m-%d")
        asyncio.run(db.insert_message(-200, "闲聊群", 7, 13, "王五", "今天的消息", 1_800_000_007, today))
        _login(client)

        def tags(url):
            text = client.get(url).text
            feed = re.search(r'<div id="msg-feed"[^>]*>', text).group(0)
            button = re.search(r'<button type="button" id="feed-refresh"[^>]*>', text).group(0)
            return text, feed, button

        feed_attrs = ['hx-trigger="feed-refresh"', 'hx-select="#msg-feed"', 'hx-swap="outerHTML"',
                      'hx-disinherit="*"', "hx-request='{\"timeout\": 15000}'", "endsWith('/login')"]
        # Every refresh URL pins the view's date, so a refresh after midnight stays on the date shown.
        cases = [
            # Auto: today's first page, including an empty one (the button must still be there).
            ("/messages", "1", f"date={today}"),
            (f"/messages?date={today}&group_id=-200", "1", f"date={today}&amp;group_id=-200"),
            ("/messages?group_id=-999", "1", f"group_id=-999&amp;date={today}"),
            # Manual only: the button refreshes the same view it is on.
            ("/messages?date=2026-06-19", "0", "date=2026-06-19"),
            ("/messages?page=2", "0", f"page=2&amp;date={today}"),
            ("/messages?msg=7", "0", f"msg=7&amp;date={today}"),
            ("/messages?date=2026-06-19&group_id=-200&msg=3", "0", "date=2026-06-19&amp;group_id=-200&amp;msg=3"),
        ]
        for url, auto, query in cases:
            text, feed, button = tags(url)
            assert f'data-auto="{auto}"' in feed and f'hx-get="/messages?{query}"' in feed, (url, feed)
            for attr in feed_attrs:
                assert attr in feed, (url, attr)
            assert "hx-preserve" in button and f'data-state="{"auto" if auto == "1" else "manual"}"' in button, button
            assert "htmx.trigger(f, 'feed-refresh')" in text, url
        text, _, _ = tags("/messages")
        assert re.search(r'<span id="block--200-7" hx-preserve>', text) and '<span id="bio--200-7" hx-preserve>' in text
        text, feed, _ = tags("/messages?group_id=-999")
        assert 'data-total="0"' in feed and re.search(r'font-weight:700;">\s*共 0 条\s*</span>', text)
        assert 'data-total="1"' in tags(f"/messages?date={today}&group_id=-200")[1]
        assert '<div id="msg-feed"' not in client.get("/messages?tab=blocked").text


def test_export_markdown_json_filters_and_empty(tmp_path):
    with _client(tmp_path) as (client, _db):
        assert client.get("/messages/export", follow_redirects=False).status_code == 303
        _login(client)

        response = client.get("/messages/export?format=md&date_from=2026-06-19&date_to=2026-06-19")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/markdown")
        assert "attachment" in response.headers["content-disposition"]
        assert "| 币圈群 | 李四 | 2 | 减半之后会涨吗 |" in response.text
        assert "闲聊群" in response.text
        assert "今天讨论比特币减半" not in response.text

        response = client.get("/messages/export?format=json&group_id=-100&sender=张")
        rows = json.loads(response.content)
        assert [r["message_id"] for r in rows] == [1]
        assert set(rows[0]) == {
            "time", "timestamp", "biz_date", "group_id", "group_name",
            "sender_id", "sender_name", "message_id", "text",
        }

        response = client.get("/messages/export?format=json&sender=14")
        assert [r["message_id"] for r in json.loads(response.content)] == [4]

        response = client.get("/messages/export?format=json&date_from=2030-01-01")
        assert response.status_code == 200
        assert json.loads(response.content) == []

        assert client.get("/messages/export?format=xml").status_code == 400
