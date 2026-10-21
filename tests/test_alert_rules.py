from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from bot import Bot
from config import Config
from database import Database
from dedup import DedupEngine
from web import create_app
from web.auth import CSRF_COOKIE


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
    def __init__(self, admins: set[int]):
        self.admins = admins
        self.permission_calls = 0

    async def get_permissions(self, chat_id, sender_id):
        self.permission_calls += 1
        is_admin = sender_id in self.admins
        return SimpleNamespace(is_admin=is_admin, is_creator=False)


def _message(chat_id: int, sender_id: int):
    return SimpleNamespace(
        chat_id=chat_id, sender_id=sender_id, post_author="", sender=SimpleNamespace(first_name=f"u{sender_id}")
    )


@pytest.fixture
def env(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    asyncio.run(db.connect())
    for gid in (-100, -200):
        asyncio.run(db.upsert_group(gid, f"群{abs(gid)}"))
    asyncio.run(db.set_setting("alert_keywords", "抽奖\n福利"))
    bot = Bot(_config(str(tmp_path / "t.db")), db, DedupEngine())
    bot._client = FakeClient(admins={1})
    sent: list[str] = []

    async def callback(text):
        sent.append(text)

    bot._alert_callback = callback
    yield db, bot, sent
    asyncio.run(db.close())


def _check(bot, chat_id, sender_id, text):
    asyncio.run(bot._check_alert(_message(chat_id, sender_id), "群", text))


def test_global_keywords_admin_only_by_default(env):
    db, bot, sent = env
    asyncio.run(bot._reload_alert_keywords())
    _check(bot, -100, 2, "今晚抽奖")
    _check(bot, -100, 1, "今晚抽奖")
    assert len(sent) == 1 and "(管理员)" in sent[0]
    assert asyncio.run(db.get_alert_count(is_read=False)) == 1


def test_group_keywords_override_global_and_members_toggle(env):
    db, bot, sent = env
    asyncio.run(db.update_group_alert_config(-100, "空投", 0, True))
    asyncio.run(bot._reload_alert_keywords())
    calls_before = bot._client.permission_calls

    _check(bot, -100, 2, "今晚抽奖")
    _check(bot, -100, 2, "空投来了")
    _check(bot, -200, 2, "今晚抽奖")

    assert len(sent) == 1 and "空投" in sent[0] and "(管理员)" not in sent[0]
    assert bot._client.permission_calls == calls_before + 1


def test_cooldown_suppresses_repeat_per_group_keyword(env):
    db, bot, sent = env
    asyncio.run(db.set_setting("alert_cooldown_seconds", "600"))
    asyncio.run(bot._reload_alert_keywords())

    _check(bot, -100, 1, "抽奖")
    _check(bot, -100, 1, "抽奖again")
    _check(bot, -100, 1, "抽奖 福利")
    _check(bot, -200, 1, "抽奖")

    assert len(sent) == 3
    assert "关键词: 福利" in sent[1]

    bot._alert_last_sent = {k: v - 601 for k, v in bot._alert_last_sent.items()}
    _check(bot, -100, 1, "抽奖")
    assert len(sent) == 4


def test_alert_read_routes_and_group_config_require_csrf(env, tmp_path):
    db, _bot, _sent = env
    for gid in (-100, -100, -200):
        asyncio.run(db.insert_alert(gid, "群", 1, "u", "抽奖", "抽奖"))
    app = create_app(_config(str(tmp_path / "t.db")), db)
    with TestClient(app) as client:
        client.post("/login", data={"password": "secret"}, follow_redirects=False)
        csrf = client.cookies.get(CSRF_COOKIE, "")

        assert client.post("/alerts/1/read").status_code == 403
        assert client.post("/alerts/1/read", data={"csrf_token": csrf}).status_code == 200
        assert asyncio.run(db.get_alert_count(is_read=False)) == 2

        response = client.get("/alerts?read=unread")
        assert "未读 2 条" in response.text
        assert "标为已读" in response.text

        response = client.post(
            "/alerts/read-all", data={"csrf_token": csrf, "group_id": "-100"}, follow_redirects=False
        )
        assert response.status_code == 303
        assert asyncio.run(db.get_alert_count(is_read=False, group_id=-200)) == 1
        assert asyncio.run(db.get_alert_count(is_read=False)) == 1

        assert client.post("/groups/-100/alerts", data={"alert_keywords": "x"}).status_code == 403
        response = client.post(
            "/groups/-100/alerts",
            data={
                "csrf_token": csrf,
                "alert_keywords": "空投\n红包",
                "alert_cooldown_seconds": "99999",
                "alert_members_enabled": "1",
            },
        )
        assert response.status_code == 200
        cfg = asyncio.run(db.get_group_alert_configs())[-100]
        assert cfg == {
            "keywords": ["空投", "红包"],
            "keywords_raw": "空投\n红包",
            "cooldown_seconds": 86400,
            "members_enabled": True,
        }
        assert client.post("/groups/1/alerts", data={"csrf_token": csrf}).status_code == 404


def test_cooldown_holds_under_concurrent_handlers_and_releases_on_failure(env):
    db, bot, sent = env
    asyncio.run(db.set_setting("alert_cooldown_seconds", "600"))
    asyncio.run(bot._reload_alert_keywords())

    async def slow_callback(text):
        await asyncio.sleep(0.05)
        sent.append(text)

    bot._alert_callback = slow_callback

    async def burst():
        await asyncio.gather(*(bot._check_alert(_message(-100, 1), "群", "抽奖") for _ in range(3)))

    asyncio.run(burst())
    assert len(sent) == 1

    async def failing_callback(text):
        raise RuntimeError("telegram down")

    bot._alert_callback = failing_callback
    _check(bot, -200, 1, "福利")
    assert (-200, "福利") not in bot._alert_last_sent
    bot._alert_callback = slow_callback
    _check(bot, -200, 1, "福利")
    assert len(sent) == 2
