from __future__ import annotations

import asyncio
from contextlib import contextmanager

from fastapi.testclient import TestClient

from config import Config
from database import Database
from summarizer import Summarizer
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


@contextmanager
def _client(tmp_path, monkeypatch, answer_for):
    """answer_for(user_prompt) -> answer text; keyword calls get '比特币 减半'."""
    calls: list[str] = []

    async def fake_llm(self, system_prompt, user_prompt):
        calls.append(user_prompt)
        if "关键词" in system_prompt:
            return "比特币，减半"
        return answer_for(user_prompt)

    monkeypatch.setattr(Summarizer, "_call_llm", fake_llm)
    db_path = str(tmp_path / "t.db")
    db = Database(db_path)
    asyncio.run(db.connect())
    rows = [
        (-100, "币圈群", 1, "今天讨论比特币减半", "2026-06-18"),
        (-200, "闲聊群", 2, "比特币又涨了 <b>x</b>", "2026-06-19"),
        (-200, "闲聊群", 3, "吃饭了吗", "2026-06-19"),
    ]
    for gid, gname, mid, text, day in rows:
        asyncio.run(db.insert_message(gid, gname, mid, 1, "张三", text, 1_800_000_000 + mid, day))
    app = create_app(_config(db_path), db)
    try:
        with TestClient(app) as client:
            client.post("/login", data={"password": "secret"}, follow_redirects=False)
            yield client, calls
    finally:
        asyncio.run(db.close())


def _ask(client, **data):
    data.setdefault("csrf_token", client.cookies.get(CSRF_COOKIE, ""))
    return client.post("/qa", data=data)


def test_qa_whole_sentence_retrieves_and_links_cited_sources(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch, lambda p: "币圈群讨论过减半 [m:1]，另有 [m:999]") as (client, calls):
        response = _ask(client, question="最近哪个群讨论过比特币减半？")
        assert response.status_code == 200
        assert '<a class="qa-ref" href="#hit-1">[m:1]</a>' in response.text
        assert "[m:999]" in response.text and 'href="#hit-999"' not in response.text
        assert "引用的消息" in response.text
        assert 'id="hit-1"' in response.text and 'id="hit-2"' not in response.text
        assert "[m:1][" in calls[1] and "[m:2][" in calls[1] and "吃饭" not in calls[1]


def test_qa_filters_restrict_sources_and_escape(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch, lambda p: "没有引用") as (client, calls):
        response = _ask(client, question="比特币怎么了", group_id="-200", date_from="2026-06-19")
        assert "检索到的消息（回答未标注引用）" in response.text
        assert 'id="hit-2"' in response.text and 'id="hit-1"' not in response.text
        assert "<b>x</b>" not in response.text
        assert "[m:1][" not in calls[1]


def test_qa_no_retrieval_skips_answer_generation(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch, lambda p: "不应调用") as (client, calls):
        response = _ask(client, question="比特币", date_from="2030-01-01")
        assert "没有检索到相关消息" in response.text
        assert len(calls) == 1


def test_qa_requires_auth_and_csrf(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch, lambda p: "x") as (client, calls):
        assert client.post("/qa", data={"question": "比特币"}).status_code == 403
        assert client.get("/qa").status_code == 200
        client.cookies.clear()
        assert client.get("/qa", follow_redirects=False).status_code == 303
        assert calls == []
