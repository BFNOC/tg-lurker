"""用新号按群名全局搜索，导出 monitored_groups 里公开群的 t.me 链接。

只读：不加群、不改库。新号单独存 session（data/finder.session），不碰 tg-lurker 自己的。
搜到的群按 group_id 比对，群 ID 全局唯一，对上才算同一个群，不会撞名。
私有群全局搜不到，会标「未找到」。

用法（服务器 compose 目录，先把本文件放进 ./data/）：
  docker compose run --rm -it tg-lurker python data/find_public_groups.py
结果写到 ./data/public_groups.csv，每行写完即落盘；中断后重跑会跳过已有结论的群，只搜没搜过的和出错的。

不能拿旧号 session 的 entities 表代替这个搜索：Telethon 1.37 断开时会把内存里的实体
以 InputPeer 形式回写（telegrambaseclient._save_states_and_entities），InputPeer 不带用户名，
insert or replace 会把缓存里的 username 覆盖成空，公开群也会显示成没用户名。
"""
import asyncio
import csv
import os
import random
import sqlite3

from telethon import TelegramClient, functions, utils
from telethon.errors import FloodWaitError, RPCError

DB_PATH = os.getenv("DB_PATH", "./data/messages.db").strip()
DATA_DIR = os.path.dirname(os.path.abspath(DB_PATH))
OUT_PATH = os.path.join(DATA_DIR, "public_groups.csv")
SESSION_PATH = os.path.join(DATA_DIR, "finder.session")
INTERVAL = (30, 60)  # 两次搜索之间随机等待秒数
MAX_FLOOD_RETRIES = 3


def build_proxy() -> tuple | None:
    """与 bot.py 的 _build_proxy 一致，读同一组 PROXY_* 环境变量。"""
    kind = os.getenv("PROXY_TYPE", "").strip().lower()
    host = os.getenv("PROXY_HOST", "").strip()
    if not kind or not host:
        return None
    import socks
    proxy_type = {"socks5": socks.SOCKS5, "socks4": socks.SOCKS4, "http": socks.HTTP}.get(kind)
    if proxy_type is None:
        return None
    return (proxy_type, host, int(os.getenv("PROXY_PORT", "0") or 0))


def public_link(chat) -> str:
    """取群的公开用户名；新版多用户名的群 username 可能为空，回退到 usernames 里第一个启用的。"""
    name = getattr(chat, "username", None)
    if not name:
        name = next((u.username for u in getattr(chat, "usernames", None) or [] if u.active), None)
    return f"https://t.me/{name}" if name else ""


def match(chats, group_id: int):
    """在搜索结果里按 tg-lurker 存的 group_id（带 -100 前缀的 peer id）找同一个群。"""
    return next((c for c in chats if utils.get_peer_id(c) == group_id), None)


async def request_with_retry(client: TelegramClient, request):
    """发请求；FloodWait 每次都打印并按要求等待后重试，连续超限才放弃。"""
    for attempt in range(1, MAX_FLOOD_RETRIES + 1):
        try:
            return await client(request)
        except FloodWaitError as e:
            print(f"  FloodWait {e.seconds}s（第 {attempt}/{MAX_FLOOD_RETRIES} 次），等待后重试")
            await asyncio.sleep(e.seconds + 5)
    raise RuntimeError(f"FloodWait 连续 {MAX_FLOOD_RETRIES} 次，跳过")


async def main() -> None:
    db = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    groups = db.execute("SELECT group_id, group_name FROM monitored_groups ORDER BY group_name").fetchall()
    db.close()

    # flood_sleep_threshold=0：所有 FloodWait 都交给 search() 处理并打印，不让 telethon 静默睡过去
    client = TelegramClient(
        SESSION_PATH, int(os.environ["API_ID"]), os.environ["API_HASH"],
        proxy=build_proxy(), flood_sleep_threshold=0,
    )
    await client.start()
    me = await client.get_me()
    print(f"已登录 {me.first_name}（id {me.id}），共 {len(groups)} 个群")

    # 续跑：上次已有结论的群跳过，只搜没搜过的和出错的
    done: dict[int, list[str]] = {}
    if os.path.exists(OUT_PATH):
        with open(OUT_PATH, encoding="utf-8-sig", newline="") as f:
            done = {int(r[1]): r for r in list(csv.reader(f))[1:] if not r[3].startswith("出错")}
    found = sum(bool(r[2]) for r in done.values())
    groups = [g for g in groups if g[0] not in done]
    print(f"上次已有结论 {len(done)} 个（找到 {found} 个），本次搜 {len(groups)} 个，预计 {len(groups) * 45 // 60} 分钟")

    new_file = not os.path.exists(OUT_PATH)
    with open(OUT_PATH, "a", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        if new_file:
            writer.writerow(["群名", "group_id", "链接", "状态"])
        for i, (group_id, name) in enumerate(groups, 1):
            link = ""
            try:
                res = await request_with_retry(client, functions.contacts.SearchRequest(q=name, limit=50))
                chat = match(res.chats, group_id)
                if chat is None:
                    status = f"未找到（搜到 {len(res.chats)} 个群/频道，ID 都不匹配）"
                else:
                    link = public_link(chat)
                    status = "找到" if link else "找到但无公开用户名"
            except (RPCError, RuntimeError) as e:
                status = f"出错 {type(e).__name__}: {e}"
            found += bool(link)
            writer.writerow([name, group_id, link, status])
            f.flush()
            print(f"[{i}/{len(groups)}] {name} -> {link or status}")
            if i < len(groups):
                await asyncio.sleep(random.uniform(*INTERVAL))

    print(f"完成：累计 {found}/{len(done) + len(groups)} 个找到链接，结果在 {OUT_PATH}")
    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
