from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from config import Config
from database import Database
from summarizer import Summarizer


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


async def _insert(db: Database, message_id: int, text: str, biz_date: str = "2026-06-18", group_id: int = -100) -> None:
    await db.insert_message(
        group_id, "群", message_id, sender_id=1, sender_name="用户",
        text=text, timestamp=1_800_000_000 + message_id, biz_date=biz_date,
    )


async def _fts_ids(db: Database, query: str) -> list[int]:
    cursor = await db.conn.execute(
        "SELECT m.message_id FROM messages_fts f JOIN messages m ON m.id = f.rowid "
        "WHERE messages_fts MATCH ? ORDER BY m.message_id",
        (query,),
    )
    return [r[0] for r in await cursor.fetchall()]


def test_fts_tracks_insert_and_delete_for_chinese(tmp_path):
    async def run():
        db = Database(str(tmp_path / "t.db"))
        await db.connect()
        try:
            assert db.fts_enabled
            await _insert(db, 1, "今天群里讨论比特币减半的事情")
            await _insert(db, 2, "无关内容")
            assert await _fts_ids(db, '"比特币"') == [1]

            await db.conn.execute("DELETE FROM messages WHERE message_id = 1")
            await db.conn.commit()
            assert await _fts_ids(db, '"比特币"') == []
        finally:
            await db.close()

    asyncio.run(run())


def test_fts_backfills_existing_messages_once(tmp_path):
    db_path = str(tmp_path / "old.db")

    async def setup():
        db = Database(db_path)
        await db.connect()
        await db.close()

    asyncio.run(setup())
    raw = sqlite3.connect(db_path)
    raw.executescript(
        """DROP TRIGGER trg_messages_fts_insert;
           DROP TRIGGER trg_messages_fts_delete;
           DROP TRIGGER trg_messages_fts_update;
           DROP TABLE messages_fts;"""
    )
    raw.execute(
        "INSERT INTO messages (group_id, group_name, message_id, text, timestamp, biz_date) "
        "VALUES (-100, '群', 7, '旧库里的以太坊消息', 1800000000, '2026-06-01')"
    )
    raw.commit()
    raw.close()

    async def run():
        db = Database(db_path)
        await db.connect()
        try:
            assert await _fts_ids(db, '"以太坊"') == [7]
        finally:
            await db.close()
        db = Database(db_path)
        await db.connect()
        try:
            assert await _fts_ids(db, '"以太坊"') == [7]
        finally:
            await db.close()

    asyncio.run(run())


def test_new_columns_and_summary_tasks_have_safe_defaults(tmp_path):
    async def run():
        db = Database(str(tmp_path / "t.db"))
        await db.connect()
        try:
            await db.conn.execute(
                "INSERT INTO monitored_groups (group_id, group_name) VALUES (-100, '群')"
            )
            await db.conn.execute(
                "INSERT INTO alerts (group_id, group_name, keywords, message_text) VALUES (-100, '群', 'k', 't')"
            )
            await db.conn.execute(
                "INSERT INTO summary_tasks (scope, trigger) VALUES ('global', 'scheduled')"
            )
            cursor = await db.conn.execute(
                "SELECT alert_keywords, alert_cooldown_seconds, alert_members_enabled FROM monitored_groups"
            )
            assert await cursor.fetchone() == (None, 0, 0)
            cursor = await db.conn.execute("SELECT is_read FROM alerts")
            assert await cursor.fetchone() == (0,)
            cursor = await db.conn.execute("SELECT attempt, status, finished_at FROM summary_tasks")
            assert await cursor.fetchone() == (0, "running", None)
        finally:
            await db.close()

    asyncio.run(run())


def test_retention_counts_from_summary_creation_for_auto_and_manual(tmp_path):
    db_path = str(tmp_path / "t.db")
    tz = ZoneInfo("Asia/Shanghai")
    old_dt = datetime.now(tz) - timedelta(days=30)
    old = old_dt.strftime("%Y-%m-%d")
    recent = datetime.now(tz).strftime("%Y-%m-%d")

    async def run():
        db = Database(db_path)
        await db.connect()
        try:
            await _insert(db, 1, "旧的已摘要", biz_date=old)
            await _insert(db, 2, "旧的未摘要", biz_date=old, group_id=-200)
            await _insert(db, 3, "旧的仅手动摘要", biz_date=old, group_id=-300)
            await _insert(db, 4, "新的已摘要", biz_date=recent)
            await _insert(db, 5, "旧的摘要之后到达", biz_date=old)
            await _insert(db, 6, "旧日期刚补跑手动摘要", biz_date=old, group_id=-400)
            covered = 1_800_000_000 + 1
            auto_old = await db.insert_summary(old, -100, "群", 1, "s", biz_period="daily", covered_until=covered)
            manual_old = await db.insert_summary(
                old, -300, "群", 1, "s", biz_period="manual_10:00:00", covered_until=covered + 10
            )
            backfill = await db.insert_summary(
                old, -400, "群", 1, "s", biz_period="manual_11:00:00", covered_until=covered + 10
            )
            recent_id = await db.insert_summary(recent, -100, "群", 1, "s", biz_period="daily", covered_until=covered + 10)
            await db.conn.execute(
                "UPDATE summaries SET created_at = ? WHERE id IN (?, ?)",
                (int(old_dt.timestamp()), auto_old, manual_old),
            )
            await db.conn.commit()

            summarizer = Summarizer(_config(db_path), db)
            await summarizer._cleanup_expired()

            cursor = await db.conn.execute("SELECT message_id FROM messages ORDER BY message_id")
            assert [r[0] for r in await cursor.fetchall()] == [2, 4, 5, 6]
            assert await _fts_ids(db, '"已摘要"') == [4]
            cursor = await db.conn.execute("SELECT id FROM summaries ORDER BY id")
            assert [r[0] for r in await cursor.fetchall()] == [backfill, recent_id]
        finally:
            await db.close()

    asyncio.run(run())


def test_fts_init_rolls_back_when_rebuild_fails(tmp_path):
    db_path = str(tmp_path / "crash.db")
    raw = sqlite3.connect(db_path)
    raw.execute(
        "CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, group_id INTEGER NOT NULL, "
        "group_name TEXT NOT NULL, message_id INTEGER NOT NULL, sender_id INTEGER, sender_name TEXT, "
        "text TEXT NOT NULL, timestamp INTEGER NOT NULL, biz_date TEXT NOT NULL, "
        "created_at INTEGER NOT NULL DEFAULT (strftime('%s', 'now')), UNIQUE(group_id, message_id))"
    )
    raw.execute(
        "INSERT INTO messages (group_id, group_name, message_id, text, timestamp, biz_date) "
        "VALUES (-100, '群', 9, '崩溃前的狗狗币消息', 1800000000, '2026-06-01')"
    )
    raw.commit()
    raw.close()

    async def crash():
        db = Database(db_path)
        original = Database._migrate_messages_fts

        async def failing(self):
            real_execute = self.conn.execute

            async def execute(sql, *args):
                if "'rebuild'" in sql:
                    raise sqlite3.DatabaseError("simulated crash during rebuild")
                return await real_execute(sql, *args)

            self.conn.execute = execute
            try:
                await original(self)
            finally:
                self.conn.execute = real_execute

        Database._migrate_messages_fts = failing
        try:
            try:
                await db.connect()
            except sqlite3.DatabaseError:
                pass
            else:
                raise AssertionError("connect should fail")
            cursor = await db.conn.execute(
                "SELECT name FROM sqlite_master WHERE name LIKE '%messages_fts%'"
            )
            assert await cursor.fetchall() == []
        finally:
            Database._migrate_messages_fts = original
            await db.close()

    asyncio.run(crash())

    async def restart():
        db = Database(db_path)
        await db.connect()
        try:
            assert db.fts_enabled
            assert await _fts_ids(db, '"狗狗币"') == [9]
        finally:
            await db.close()

    asyncio.run(restart())
