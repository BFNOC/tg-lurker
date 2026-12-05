from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from config import Config
from database import Database
from scheduler import SummaryScheduler
from summarizer import Summarizer
from web import create_app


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


class FakeSummarizer:
    def __init__(self, daily_results=None, incremental=None):
        self._daily_results = daily_results
        self._incremental = incremental

    async def run_daily_summary(self, group_ids=None, biz_date=None, biz_period="daily", skip_existing=False, progress=None):
        self.biz_dates = getattr(self, "biz_dates", []) + [biz_date]
        result = self._daily_results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    async def run_incremental_summary(self, group_id):
        if isinstance(self._incremental, Exception):
            raise self._incremental
        return self._incremental

    def format_report(self, results):
        return "report"

    def format_incremental_report(self, result):
        return "report"


def _results(groups=1, errors=()):
    return {
        "date": "2026-06-18",
        "biz_period": "daily",
        "groups": [{"name": f"g{i}"} for i in range(groups)],
        "failed": [e.split(":")[0] for e in errors],
        "errors": list(errors),
    }


async def _tasks(db: Database) -> list[dict]:
    return list(reversed(await db.get_recent_summary_tasks(limit=20)))


@pytest.fixture
def db(tmp_path):
    database = Database(str(tmp_path / "t.db"))
    asyncio.run(database.connect())
    asyncio.run(database.conn.execute("INSERT INTO monitored_groups (group_id, group_name) VALUES (-100, '群')"))
    asyncio.run(database.conn.commit())
    yield database
    asyncio.run(database.close())


def test_global_partial_failure_records_error_and_retry(db, tmp_path):
    fake = FakeSummarizer(daily_results=[_results(1, ["群B: RuntimeError: All 1 LLM providers failed"]), _results(1)])
    sched = SummaryScheduler(_config(str(tmp_path / "t.db")), fake, db=db)

    asyncio.run(sched._attempt_global_summary(0, "2026-06-18"))
    (retry_job,) = sched._scheduler.get_jobs()
    assert retry_job.id == "summary:retry:global:1"
    assert retry_job.args == (1, "2026-06-18")
    asyncio.run(sched._attempt_global_summary(*retry_job.args))

    first, second = asyncio.run(_tasks(db))
    assert (first["scope"], first["trigger"], first["attempt"], first["status"]) == ("global", "scheduled", 0, "failed")
    assert "群B: RuntimeError: All 1 LLM providers failed" in first["error"]
    assert first["summary_count"] == 1 and first["next_run_at"] is not None
    assert fake.biz_dates == ["2026-06-18", "2026-06-18"]
    assert (first["biz_date"], second["biz_date"]) == ("2026-06-18", "2026-06-18")
    assert (second["trigger"], second["attempt"], second["status"], second["error"]) == ("retry", 1, "success", None)


def test_global_last_attempt_has_no_retry(db, tmp_path):
    fake = FakeSummarizer(daily_results=[ValueError("db locked")])
    sched = SummaryScheduler(_config(str(tmp_path / "t.db")), fake, db=db)
    asyncio.run(sched._attempt_global_summary(SummaryScheduler.MAX_RETRIES - 1, "2026-06-18"))
    (task,) = asyncio.run(_tasks(db))
    assert (task["status"], task["error"], task["next_run_at"]) == ("failed", "ValueError: db locked", None)
    assert sched._scheduler.get_jobs() == []


def test_group_summary_skip_and_failure(db, tmp_path):
    sched = SummaryScheduler(_config(str(tmp_path / "t.db")), FakeSummarizer(incremental=None), db=db)
    asyncio.run(sched._attempt_group_summary(-100, 0))
    sched._summarizer = FakeSummarizer(incremental=RuntimeError("LLM returned an empty summary"))
    asyncio.run(sched._attempt_group_summary(-100, 0))

    skipped, failed = asyncio.run(_tasks(db))
    assert (skipped["scope"], skipped["group_id"], skipped["status"]) == ("group:-100", -100, "skipped")
    assert failed["status"] == "failed" and "empty summary" in failed["error"]
    assert asyncio.run(db.get_latest_group_summary_tasks())[-100]["id"] == failed["id"]


def test_manual_trigger_records_task(db, tmp_path):
    fake = FakeSummarizer(daily_results=[_results(2)])
    sched = SummaryScheduler(_config(str(tmp_path / "t.db")), fake, db=db)
    asyncio.run(sched.trigger_now(group_ids=[-100], biz_date="2026-06-18", biz_period="manual_10:00:00"))
    (task,) = asyncio.run(_tasks(db))
    assert (task["scope"], task["trigger"], task["group_id"], task["status"], task["summary_count"]) == (
        "manual", "manual", -100, "success", 2,
    )


def test_incremental_llm_failure_raises_with_reason(db, tmp_path):
    summarizer = Summarizer(_config(str(tmp_path / "t.db")), db)

    async def failing_llm(system_prompt, user_prompt):
        raise RuntimeError("All 1 LLM providers failed (APIConnectionError)")

    summarizer._call_llm = failing_llm

    async def run():
        from datetime import datetime
        today = datetime.now(summarizer._tz).strftime("%Y-%m-%d")
        for i in range(6):
            await db.insert_message(-100, "群", i, 1, "u", f"消息{i}", 1_800_000_000 + i, today)
        with pytest.raises(RuntimeError, match="APIConnectionError"):
            await summarizer.run_incremental_summary(-100)

    asyncio.run(run())


def test_connect_marks_stale_running_tasks_interrupted(tmp_path):
    path = str(tmp_path / "t.db")

    async def first():
        db = Database(path)
        await db.connect()
        await db.start_summary_task("global", "scheduled")
        await db.close()

    asyncio.run(first())

    async def second():
        db = Database(path)
        await db.connect()
        (task,) = await db.get_recent_summary_tasks()
        await db.close()
        return task

    task = asyncio.run(second())
    assert task["status"] == "interrupted" and task["finished_at"] is not None


def test_dashboard_and_groups_render_task_status(db, tmp_path):
    async def seed():
        task_id = await db.start_summary_task("global", "scheduled")
        await db.finish_summary_task(task_id, "failed", 0, "RuntimeError: 群A: boom", 1_900_000_000)
        task_id = await db.start_summary_task("group:-100", "scheduled", group_id=-100)
        await db.finish_summary_task(task_id, "failed", 0, "RuntimeError: group boom")

    asyncio.run(seed())
    app = create_app(_config(str(tmp_path / "t.db")), db)
    with TestClient(app) as client:
        client.post("/login", data={"password": "secret"}, follow_redirects=False)
        response = client.get("/dashboard")
        assert response.status_code == 200
        assert "摘要任务状态" in response.text
        assert "RuntimeError: 群A: boom" in response.text
        assert "重试" in response.text
        response = client.get("/groups")
        assert response.status_code == 200
        assert "RuntimeError: group boom" in response.text


def test_manual_summary_progress_tracks_each_group(db, tmp_path):
    asyncio.run(db.conn.execute("INSERT INTO monitored_groups (group_id, group_name) VALUES (-200, '群B')"))
    asyncio.run(db.conn.commit())
    asyncio.run(db.insert_message(-200, "群B", 1, sender_id=1, sender_name="u", text="hi",
                                  timestamp=1_800_000_000, biz_date="2026-06-18"))
    summarizer = Summarizer(_config(str(tmp_path / "t.db")), db)
    progress = {"state": "waiting"}
    seen = []

    async def failing_group(biz_date, group_id, group_name):
        seen.append((progress["state"], progress["done"], progress["total"], progress["current"]))
        return None

    summarizer.summarize_group = failing_group
    asyncio.run(summarizer.run_daily_summary(biz_date="2026-06-18", biz_period="manual_10:00:00", progress=progress))

    assert [s[:3] for s in seen] == [("running", 0, 2), ("running", 1, 2)]
    assert sorted(s[3] for s in seen) == ["群", "群B"]
    assert (progress["state"], progress["done"], progress["current"], progress["failed"]) == ("cleanup", 2, None, ["群B"])


def test_summary_progress_endpoint(db, tmp_path):
    from web import routes

    app = create_app(_config(str(tmp_path / "t.db")), db)
    with TestClient(app) as client:
        assert client.get("/summary/progress?id=x", follow_redirects=False).status_code == 303
        client.post("/login", data={"password": "secret"}, follow_redirects=False)
        assert client.get("/summary/progress?id=x").json() == {"state": "unknown"}
        routes._summary_progress["x"] = {"state": "running", "total": 3, "done": 1, "current": "群", "failed": ["群B"]}
        try:
            assert client.get("/summary/progress?id=x").json() == {
                "state": "running", "total": 3, "done": 1, "current": "群", "failed": ["群B"],
            }
        finally:
            routes._summary_progress.clear()


def test_trigger_route_registers_progress_only_while_running(db, tmp_path):
    from web import routes
    from web.auth import CSRF_COOKIE

    class FakeScheduler:
        _summarizer = FakeSummarizer()

        async def trigger_now(self, group_ids=None, biz_date=None, biz_period=None, progress=None):
            self.registered = routes._summary_progress.get("p1") is progress
            return _results(1)

    sched = FakeScheduler()
    app = create_app(_config(str(tmp_path / "t.db")), db, scheduler=sched)
    with TestClient(app) as client:
        client.post("/login", data={"password": "secret"}, follow_redirects=False)
        response = client.post("/summary/trigger", data={"progress_id": "p1", "csrf_token": client.cookies.get(CSRF_COOKIE)})
    assert response.status_code == 200 and "report" in response.text
    assert sched.registered is True
    assert "p1" not in routes._summary_progress
