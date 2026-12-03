"""换号后找回群的进群清单：Web 群组页导出和离线命令共用同一份 CSV。

账号失效后 session 未授权，tg-lurker 启动时会退出，Web 也打不开。这时离线导出：
  docker compose run --rm -T tg-lurker python rejoin_export.py data/rejoin-list.csv
只读打开数据库（不迁移、不改任务状态），不连 Telegram；先写独占的临时文件，成功后才替换目标文件，权限 0600；
拒绝写到数据库本身或它的 -wal/-shm/-journal 上。数据库路径和时区读 DB_PATH、TZ，和主程序一样先看环境变量、
再看当前目录的 .env。
"""
from __future__ import annotations

import csv
import io
import os
import sqlite3
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from database import REJOIN_ROW_KEYS, rejoin_rows_sql

COLUMNS = (
    ("群名", "group_name"), ("group_id", "group_id"), ("监控状态", "is_active"),
    ("公开链接", "public_username"), ("公开链接更新时间", "synced_at"), ("手动链接", "manual_links"),
    ("绑定频道/群", "linked_chat"), ("简介里的链接", "about_links"), ("群简介", "about"),
    ("简介更新时间", "about_fetched_at"), ("管理员", "admins"), ("管理员更新时间", "admins_fetched_at"),
    ("最近检查时间", "checked_at"), ("最近错误", "last_error"),
)
_TIME_KEYS = {"synced_at", "about_fetched_at", "admins_fetched_at", "checked_at"}
_BOM = "\N{ZERO WIDTH NO-BREAK SPACE}"


def _cell(key: str, value, tz: ZoneInfo):
    if value is None:
        return ""
    if key == "is_active":
        return "启用" if value else "停用"
    if key == "public_username":
        return f"https://t.me/{value}"
    if key in _TIME_KEYS:
        return datetime.fromtimestamp(value, tz).isoformat(timespec="seconds")
    # Group titles, about text and admin names are written by third parties; a cell starting with = + - @ (or
    # control/space before one) can run as a formula in Excel. The user's own manual links are left as typed;
    # group_id is an int and stays numeric.
    if isinstance(value, str) and key != "manual_links":
        if (value and not value[0].isprintable()) or value.lstrip()[:1] in ("=", "+", "-", "@"):
            return "'" + value
    return value


def rejoin_csv(rows: list[dict], tz: ZoneInfo) -> str:
    """CSV with a BOM so Excel opens the Chinese columns as UTF-8; times carry the configured offset."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([title for title, _ in COLUMNS])
    for row in rows:
        writer.writerow([_cell(key, row[key], tz) for _, key in COLUMNS])
    return _BOM + buffer.getvalue()


def read_rows(db_path: str) -> list[dict]:
    """Reads the rows read-only; columns an older database lacks come back empty."""
    con = sqlite3.connect(f"{Path(db_path).resolve().as_uri()}?mode=ro", uri=True)
    try:
        def columns(table: str) -> set[str]:
            return {r[1] for r in con.execute(f"PRAGMA table_info({table})")}

        sql = rejoin_rows_sql(columns("monitored_groups"), columns("group_rejoin_info"))
        return [dict(zip(REJOIN_ROW_KEYS, row)) for row in con.execute(sql)]
    finally:
        con.close()


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("用法: python rejoin_export.py <输出 CSV 路径>", file=sys.stderr)
        return 2
    from dotenv import load_dotenv

    load_dotenv(".env")  # same file and precedence as config.load_config: set variables win
    db_path = os.getenv("DB_PATH", "./data/messages.db").strip()
    if not os.path.isfile(db_path):
        print(f"数据库不存在：{db_path}（检查 DB_PATH）", file=sys.stderr)
        return 1
    out = Path(argv[1]).resolve()
    db = Path(db_path).resolve()
    if out in {db, *(db.with_name(db.name + s) for s in ("-wal", "-shm", "-journal"))}:
        print(f"输出路径不能是数据库文件：{out}", file=sys.stderr)
        return 1
    rows = read_rows(db_path)
    text = rejoin_csv(rows, ZoneInfo(os.getenv("TZ", "Asia/Shanghai").strip()))
    # Private invites inside: a fresh 0600 file created exclusively next to the target, renamed over it only once
    # complete, so a failed run keeps the previous export and never writes through a stale file or symlink.
    fd, tmp = tempfile.mkstemp(dir=out.parent, prefix=f".{out.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        os.replace(tmp, out)
    except BaseException:
        os.unlink(tmp)
        raise
    print(f"已导出 {len(rows)} 个群到 {out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
