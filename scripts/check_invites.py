"""用新号预览库里出现过的邀请链接，按群名对回 monitored_groups，找私有群的入口。

只调 messages.checkChatInvite 预览群名、人数、是否需审批，不加群、不改库。
复用 find_public_groups.py 的 session（data/finder.session）、代理和限流配置，两个文件放同一目录。
链接来源：messages 正文和 url_entries（摘要、Bio）里的 t.me/+xxx、t.me/joinchat/xxx。

用法（服务器 compose 目录，两个脚本都放在 ./data/）：
  docker compose run --rm -it tg-lurker python data/check_invites.py
逐条结果追加到 ./data/invite_check.csv；中断后重跑会跳过已有结论的链接，只重查出错的。
跑完按群汇总到 ./data/invite_links.csv。
"""
import asyncio
import csv
import os
import random
import re
import sqlite3

from telethon import TelegramClient, functions, types, utils
from telethon.errors import InviteHashExpiredError, InviteHashInvalidError, RPCError

from find_public_groups import DATA_DIR, DB_PATH, INTERVAL, SESSION_PATH, build_proxy, request_with_retry

CHECK_PATH = os.path.join(DATA_DIR, "invite_check.csv")
SUMMARY_PATH = os.path.join(DATA_DIR, "invite_links.csv")
CHECK_HEADER = ["邀请链接", "预览群名", "人数", "需审批", "对应 group_id", "状态", "出自"]
# 邀请 hash 只含 base64url 字符；不用 \w，免得把紧跟在链接后的中文吞进去
INVITE_RE = re.compile(r"t\.me/(?:\+|joinchat/)([A-Za-z0-9_-]+)", re.I)


def load_db() -> tuple[list[tuple[int, str]], dict[str, str]]:
    """返回监控群 [(group_id, 群名)] 和 {邀请 hash: 首次出现的来源}。"""
    db = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    groups = db.execute("SELECT group_id, group_name FROM monitored_groups ORDER BY group_name").fetchall()
    hashes: dict[str, str] = {}
    rows = db.execute(
        "SELECT group_name, text FROM messages WHERE text LIKE '%t.me/%' "
        "UNION ALL SELECT COALESCE(group_name, source_label), url FROM url_entries WHERE url LIKE '%t.me/%'"
    )
    for src, text in rows:
        for h in INVITE_RE.findall(text):
            hashes.setdefault(h, src or "")
    db.close()
    return groups, hashes


def classify(invite, groups: list[tuple[int, str]]) -> tuple[str, int | None, bool, list[int]]:
    """把 checkChatInvite 的返回对回监控群：(预览群名, 人数, 需审批, 匹配到的 group_id)。

    ChatInvitePeek/ChatInviteAlready 带完整群对象，按群 ID 比对；
    普通 ChatInvite 只有群名，按群名完全相等比对，群改过名会对不上。
    """
    if isinstance(invite, (types.ChatInviteAlready, types.ChatInvitePeek)):
        chat = invite.chat
        gid = utils.get_peer_id(chat)
        return chat.title, getattr(chat, "participants_count", None), False, [g for g, _ in groups if g == gid]
    title = (invite.title or "").strip()
    return title, invite.participants_count, bool(invite.request_needed), [g for g, n in groups if n.strip() == title]


def load_done() -> dict[str, dict]:
    """读上次的逐条结果；同一链接以最后一行为准，出错的不算有结论。"""
    rows: dict[str, dict] = {}
    if os.path.exists(CHECK_PATH):
        with open(CHECK_PATH, encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                rows[row["邀请链接"]] = row
    return rows


def write_summary(groups: list[tuple[int, str]], rows: dict[str, dict]) -> int:
    by_group: dict[int, list[dict]] = {}
    for row in rows.values():
        if row["状态"] != "匹配":
            continue
        for gid in row["对应 group_id"].split():
            by_group.setdefault(int(gid), []).append(row)
    with open(SUMMARY_PATH, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(["群名", "group_id", "可用链接", "需审批"])
        for gid, name in groups:
            matched = by_group.get(gid, [])
            writer.writerow([
                name, gid,
                " ".join(r["邀请链接"] for r in matched),
                " ".join("是" if r["需审批"] else "否" for r in matched),
            ])
    return len(by_group)


async def main() -> None:
    groups, hashes = load_db()
    done = load_done()
    # 没查过的和上次出错的都要查；已匹配、不在监控群里、已失效的跳过
    todo = [h for h in hashes if done.get(f"https://t.me/+{h}", {}).get("状态", "出错").startswith("出错")]
    print(f"库里 {len(hashes)} 个邀请链接，已有结论 {len(hashes) - len(todo)} 个，"
          f"本次检查 {len(todo)} 个，预计 {len(todo) * sum(INTERVAL) // 2 // 60} 分钟")

    client = TelegramClient(
        SESSION_PATH, int(os.environ["API_ID"]), os.environ["API_HASH"],
        proxy=build_proxy(), flood_sleep_threshold=0,
    )
    await client.start()

    new_file = not os.path.exists(CHECK_PATH)
    with open(CHECK_PATH, "a", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, CHECK_HEADER)
        if new_file:
            writer.writeheader()
        for i, h in enumerate(todo, 1):
            link = f"https://t.me/+{h}"
            row = dict.fromkeys(CHECK_HEADER, "")
            row.update({"邀请链接": link, "出自": hashes[h]})
            try:
                res = await request_with_retry(client, functions.messages.CheckChatInviteRequest(hash=h))
                title, count, approval, gids = classify(res, groups)
                row.update({
                    "预览群名": title, "人数": count if count is not None else "",
                    "需审批": "是" if approval else "",
                    "对应 group_id": " ".join(map(str, gids)),
                    "状态": "匹配" if gids else "不在监控群里",
                })
            except (InviteHashExpiredError, InviteHashInvalidError) as e:
                row["状态"] = f"已失效 {type(e).__name__}"
            except (RPCError, RuntimeError) as e:
                row["状态"] = f"出错 {type(e).__name__}: {e}"
            writer.writerow(row)
            f.flush()
            done[link] = row
            print(f"[{i}/{len(todo)}] {link} -> {row['预览群名'] or '-'} | {row['状态']}")
            if i < len(todo):
                await asyncio.sleep(random.uniform(*INTERVAL))

    await client.disconnect()
    matched = write_summary(groups, done)
    print(f"完成：{matched}/{len(groups)} 个监控群找到链接，汇总见 {SUMMARY_PATH}，逐条明细见 {CHECK_PATH}")


if __name__ == "__main__":
    asyncio.run(main())
