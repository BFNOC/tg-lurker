from __future__ import annotations

import asyncio
import logging
import mimetypes
import os
import random
import tempfile
import time
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from telethon import TelegramClient, events
from telethon.errors import ChatForwardsRestrictedError, FloodWaitError
from telethon.tl import functions
from telethon.tl.types import Channel, Chat, InputPeerUser, InputUser, MessageMediaDocument, User

from config import Config
from database import Database
from dedup import DedupEngine

logger = logging.getLogger(__name__)

BIO_TRIGGER_KEYWORDS = (
    "看主页",
    "看简介",
    "点击头像",
    "个人资料",
    "bio",
    "profile",
    "卡网自取",
    "发卡",
    "自动发货",
    "联系客服",
)

BIO_WORKER_MIN_INTERVAL = 600
BIO_WORKER_MAX_INTERVAL = 1200
BIO_WORKER_EMPTY_SLEEP = 60
BIO_DAILY_FETCH_LIMIT = 40

VIDEO_POLL_INTERVAL = 60
VIDEO_POLL_LIMIT = 300  # Telethon pages by 100, so one request per tick unless a backlog builds up
VIDEO_SEEN_MAX = 5000


class Bot:
    """Manages the Telegram userbot connection, message collection, and alert dispatch."""

    def __init__(self, config: Config, db: Database, dedup: DedupEngine) -> None:
        """Initializes the bot with config, database, and dedup engine."""
        self._config = config
        self._db = db
        self._dedup = dedup
        self._client: TelegramClient | None = None
        self._tz = ZoneInfo(config.tz)
        self._running = False
        self._ready = asyncio.Event()
        self._alert_keywords: list[str] = []
        self._alert_cooldown = 0
        self._group_alert_configs: dict[int, dict] = {}
        # ponytail: in-memory cooldown, resets on restart; persist if restarts cause duplicate pushes.
        self._alert_last_sent: dict[tuple[int, str], float] = {}
        self._alert_callback = None
        self._admin_cache: dict[tuple[int, int], tuple[bool, float]] = {}
        self._admin_cache_max = 1000
        self._filter_bots = True
        self._ad_keywords: list[str] = []
        self._bio_worker_task: asyncio.Task | None = None
        self._bio_pause_until = 0.0
        self._bio_fetch_count_today = 0
        self._bio_fetch_day = ""
        self._video_configs: dict[int, dict] = {}
        self._video_tasks: set[asyncio.Task] = set()
        # Videos already scheduled by push or poll, insertion-ordered so the oldest is evicted first.
        self._video_seen: dict[tuple[int, int], asyncio.Task] = {}
        self._video_poll_task: asyncio.Task | None = None
        # ponytail: one fallback download at a time; parallelize if several protected groups queue up.
        self._video_download_lock = asyncio.Lock()
        # Concurrent forwards of a video burst all hit FLOOD_WAIT and exhaust Telethon's retries together.
        self._video_forward_lock = asyncio.Lock()

    @property
    def client(self) -> TelegramClient:
        """Returns the underlying Telethon client."""
        assert self._client is not None
        return self._client

    @property
    def is_connected(self) -> bool:
        """Reports whether the Telegram client is connected."""
        return self._client is not None and self._client.is_connected()

    def _build_proxy(self) -> tuple | None:
        """Builds a PySocks proxy tuple from config, or None if no proxy is set."""
        if not self._config.proxy_type or not self._config.proxy_host:
            return None
        import socks
        proxy_map = {
            "socks5": socks.SOCKS5,
            "socks4": socks.SOCKS4,
            "http": socks.HTTP,
        }
        proxy_type = proxy_map.get(self._config.proxy_type.lower())
        if proxy_type is None:
            return None
        return (proxy_type, self._config.proxy_host, self._config.proxy_port)

    async def start(self) -> None:
        """Connects to Telegram, syncs groups, and begins processing messages."""
        proxy = self._build_proxy()
        self._client = TelegramClient(
            self._config.session_path,
            self._config.api_id,
            self._config.api_hash,
            proxy=proxy,
            auto_reconnect=True,
            connection_retries=10,
            retry_delay=5,
            flood_sleep_threshold=60,
            # Surface the real RPC error instead of "Request was unsuccessful N time(s)".
            raise_last_call_error=True,
            catch_up=True,
        )

        self._register_handler()

        await self._client.connect()
        logger.info("Connected to Telegram servers")

        if not await self._client.is_user_authorized():
            import sys
            if not sys.stdin.isatty():
                logger.error(
                    "Session not authorized. Run interactively first:\n"
                    "  docker compose run -it --rm tg-lurker python main.py\n"
                    "Then enter your phone number and verification code."
                )
                await self._client.disconnect()
                sys.exit(1)
            await self._client.start()

        await self._client.start()
        self._running = True
        logger.info("Telegram client connected")

        await self._sync_groups()
        await self._rebuild_dedup()
        await self._reload_alert_keywords()
        await self._reload_video_configs()
        await self._reload_filter_bots()
        await self._db.reset_running_bio_tasks()

        self._ready.set()
        self._bio_worker_task = asyncio.create_task(self._bio_fetch_worker())
        self._video_poll_task = asyncio.create_task(self._video_poll_worker())
        logger.info("Initialization complete, processing messages")

        await self._client.catch_up()
        logger.info("Catch-up dispatched")

    async def _sync_groups(self) -> None:
        """Syncs all joined Telegram groups and channels to the database."""
        async for dialog in self._client.iter_dialogs():
            entity = dialog.entity
            if isinstance(entity, (Channel, Chat)):
                await self._db.upsert_group(dialog.id, dialog.name or str(dialog.id))
        logger.info("Groups synced to database")

    async def _rebuild_dedup(self) -> None:
        """Rebuilds the dedup engine with today's messages and the current ad-keyword blocklist."""
        biz_date = self._current_biz_date()
        texts = await self._db.get_message_texts_by_date(biz_date)
        self._dedup.rebuild_from_texts(texts)
        await self._reload_ad_keywords()
        logger.info(f"Dedup rebuilt with {len(texts)} messages, {len(self._ad_keywords)} keywords")

    async def _reload_ad_keywords(self) -> None:
        """Reloads ad keywords used by message filtering and Bio candidate detection."""
        blocklist_raw = await self._db.get_setting("ad_keywords", "")
        self._ad_keywords = [k.strip().lower() for k in blocklist_raw.split("\n") if k.strip()]
        self._dedup.set_blocklist(self._ad_keywords)

    async def _reload_alert_keywords(self) -> None:
        """Reloads global alert keywords and cooldown from settings, plus per-group alert rules."""
        raw = await self._db.get_setting("alert_keywords", "")
        self._alert_keywords = [k.strip().lower() for k in raw.split("\n") if k.strip()]
        cooldown_raw = await self._db.get_setting("alert_cooldown_seconds", "0")
        try:
            self._alert_cooldown = max(0, int(cooldown_raw))
        except ValueError:
            logger.warning(f"Invalid alert_cooldown_seconds {cooldown_raw!r}, using 0")
            self._alert_cooldown = 0
        self._group_alert_configs = await self._db.get_group_alert_configs()
        overrides = sum(1 for c in self._group_alert_configs.values() if c["keywords"])
        members = sum(1 for c in self._group_alert_configs.values() if c["members_enabled"])
        logger.info(
            f"Alert rules loaded: global_keywords={len(self._alert_keywords)} cooldown={self._alert_cooldown}s "
            f"group_keyword_overrides={overrides} member_alert_groups={members}"
        )

    async def _reload_video_configs(self) -> None:
        """Reloads per-group video archive rules."""
        self._video_configs = await self._db.get_group_video_configs()
        enabled = {
            gid: f"{c['times_raw'] or 'all-day'} +{c['window_minutes']}min <={c['max_mb']}MB"
            for gid, c in self._video_configs.items()
            if c["enabled"]
        }
        logger.info(f"Video archive rules loaded: enabled_groups={len(enabled)} {enabled}")

    async def _reload_filter_bots(self) -> None:
        """Reloads the bot message filter toggle from the settings table."""
        raw = await self._db.get_setting("filter_bot_messages", "true")
        normalized = raw.strip().lower()
        if normalized not in ("true", "false"):
            logger.warning(f"Invalid filter_bot_messages value '{raw}', defaulting to true")
            normalized = "true"
        self._filter_bots = normalized == "true"

    def set_alert_callback(self, callback) -> None:
        """Registers an async callback invoked when an alert keyword is matched."""
        self._alert_callback = callback

    def _sender_display_name(self, sender, fallback_id: int | None = None) -> str | None:
        """从 Telegram User 对象提取稳定显示名。"""
        if not sender:
            return str(fallback_id) if fallback_id else None
        first = getattr(sender, "first_name", None) or ""
        last = getattr(sender, "last_name", None) or ""
        name = " ".join(part for part in (first, last) if part).strip()
        if name:
            return name
        username = getattr(sender, "username", None)
        if username:
            return f"@{username}"
        return str(fallback_id) if fallback_id else None

    def _bio_candidate_reason(self, text: str) -> tuple[bool, str, int]:
        """根据消息内容判断是否需要排队抓取发送者 Bio。"""
        text_lower = text.lower()
        matched: list[str] = []
        for kw in BIO_TRIGGER_KEYWORDS:
            if kw.lower() in text_lower:
                matched.append(kw)
        for kw in self._ad_keywords:
            if kw and kw in text_lower and kw not in matched:
                matched.append(kw)

        if not matched:
            return False, "", 0

        priority = 10 + min(len(matched), 5)
        return True, "消息命中 Bio 线索: " + ", ".join(matched[:6]), priority

    async def _record_sender_observation(
        self,
        message,
        group_name: str,
        text: str,
        candidate_info: tuple[bool, str, int] | None = None,
    ) -> None:
        """保存 sender 最近出现信息，并在疑似引流时加入 Bio 抓取队列。"""
        if not message.sender_id:
            return

        is_candidate, reason, priority = candidate_info or self._bio_candidate_reason(text)
        sender = message.sender
        if sender is None and is_candidate:
            try:
                sender = await message.get_sender()
            except Exception as e:
                logger.debug("Failed to get sender for Bio candidate %s: %s", message.sender_id, e)
        if sender is not None and not isinstance(sender, User):
            return
        access_hash = getattr(sender, "access_hash", None)
        username = getattr(sender, "username", None)
        display_name = self._sender_display_name(sender, message.sender_id)
        timestamp = int(message.date.timestamp())
        await self._db.upsert_sender_observation(
            sender_id=message.sender_id,
            access_hash=access_hash,
            username=username,
            display_name=display_name,
            group_id=message.chat_id,
            group_name=group_name,
            message_id=message.id,
            message_text=text,
            timestamp=timestamp,
        )

        if is_candidate:
            queued = await self._db.queue_bio_fetch(message.sender_id, reason, priority=priority)
            if queued:
                logger.info("Queued Bio fetch for sender %s: %s", message.sender_id, reason)

    def _reset_bio_daily_budget(self) -> None:
        """按业务时区重置 Bio 抓取每日预算。"""
        today = self._current_biz_date()
        if self._bio_fetch_day != today:
            self._bio_fetch_day = today
            self._bio_fetch_count_today = 0

    async def _bio_fetch_worker(self) -> None:
        """低速消费 Bio 抓取队列，避免频繁调用 Telegram 完整资料接口。"""
        await self._ready.wait()
        logger.info("Bio fetch worker started")
        while self._running:
            self._reset_bio_daily_budget()
            now = time.time()
            if now < self._bio_pause_until:
                await asyncio.sleep(min(BIO_WORKER_EMPTY_SLEEP, self._bio_pause_until - now))
                continue
            if self._bio_fetch_count_today >= BIO_DAILY_FETCH_LIMIT:
                await asyncio.sleep(BIO_WORKER_EMPTY_SLEEP * 5)
                continue

            task = await self._db.claim_next_bio_fetch_task()
            if not task:
                await asyncio.sleep(BIO_WORKER_EMPTY_SLEEP)
                continue

            sender_id = task["sender_id"]
            try:
                await self._fetch_and_store_bio(task)
                self._bio_fetch_count_today += 1
                logger.info("Fetched Bio for sender %s", sender_id)
            except FloodWaitError as e:
                retry_after = max(e.seconds, BIO_WORKER_EMPTY_SLEEP * 5)
                self._bio_pause_until = time.time() + retry_after
                await self._db.fail_bio_fetch(sender_id, f"FloodWait {e.seconds}s", retry_after=retry_after)
                logger.warning("Bio fetch FloodWait %ss, paused queue", e.seconds)
            except Exception as e:
                await self._db.fail_bio_fetch(sender_id, str(e))
                logger.warning("Bio fetch failed for sender %s: %s", sender_id, e)

            await asyncio.sleep(random.randint(BIO_WORKER_MIN_INTERVAL, BIO_WORKER_MAX_INTERVAL))

    async def _fetch_and_store_bio(self, task: dict) -> None:
        """调用 Telegram users.getFullUser 并保存完整 Bio 原文。"""
        assert self._client is not None
        sender_id = int(task["sender_id"])
        username = (task.get("username") or "").strip().lstrip("@")
        candidates: list[tuple[str, object, bool]] = []
        if username:
            candidates.append(("username cache", username, False))
            candidates.append(("username fresh", username, True))
        if task.get("access_hash"):
            candidates.append(("cached access_hash", InputUser(sender_id, int(task["access_hash"])), False))
        candidates.append(("sender_id", sender_id, False))

        full = None
        user = None
        resolved_access_hash = task.get("access_hash")
        last_error: Exception | None = None
        for source, candidate, fresh_resolve in candidates:
            try:
                target = await self._resolve_bio_user_target(candidate, sender_id, fresh_resolve=fresh_resolve)
                full = await self._client(functions.users.GetFullUserRequest(id=target))
                resolved_access_hash = getattr(target, "access_hash", resolved_access_hash)
                break
            except FloodWaitError:
                raise
            except Exception as e:
                last_error = e
                logger.debug("Bio fetch attempt failed for sender %s via %s: %s", sender_id, source, e)

        if full is None:
            if last_error:
                raise last_error
            raise ValueError("no Telegram user candidate available for Bio fetch")

        full_user = getattr(full, "full_user", None)
        bio_text = getattr(full_user, "about", None) if full_user else None

        for item in getattr(full, "users", []) or []:
            if isinstance(item, User) and item.id == sender_id:
                user = item
                break

        await self._db.complete_bio_fetch(
            sender_id=sender_id,
            bio_text=bio_text,
            username=getattr(user, "username", None) if user else task.get("username"),
            display_name=self._sender_display_name(user, sender_id) if user else task.get("display_name"),
            access_hash=getattr(user, "access_hash", None) if user else resolved_access_hash,
        )

    async def _resolve_bio_user_target(
        self,
        candidate: object,
        sender_id: int,
        fresh_resolve: bool = False,
    ) -> object:
        """把队列候选值解析成 users.getFullUser 可接受的用户对象。"""
        assert self._client is not None
        if isinstance(candidate, InputUser):
            target = candidate
        elif fresh_resolve:
            target = await self._client.get_entity(candidate)
        else:
            target = await self._client.get_input_entity(candidate)

        if isinstance(target, User):
            if target.id != sender_id or target.access_hash is None:
                raise ValueError("resolved Telegram user does not match sender_id")
            return InputUser(target.id, int(target.access_hash))
        if isinstance(target, InputUser):
            if target.user_id != sender_id:
                raise ValueError("resolved Telegram user does not match sender_id")
            return target
        if isinstance(target, InputPeerUser):
            if target.user_id != sender_id:
                raise ValueError("resolved Telegram user does not match sender_id")
            return InputUser(target.user_id, int(target.access_hash))
        raise ValueError("sender is not a Telegram user, skip Bio fetch")

    async def _check_alert(self, message, group_name: str, text: str) -> None:
        """Checks a message against alert rules and notifies the owner.

        Per-group keywords override global ones when set. By default only admins/creators
        trigger; groups with member alerts enabled skip the permission check entirely.
        A (group, keyword) pair inside its cooldown window does not push again.
        """
        if not self._alert_callback or not message.sender_id:
            return

        group_cfg = self._group_alert_configs.get(message.chat_id, {})
        keywords = group_cfg.get("keywords") or self._alert_keywords
        if not keywords:
            return

        text_lower = text.lower()
        matched = [kw for kw in keywords if kw in text_lower]
        if not matched:
            return

        now = time.time()
        cooldown = group_cfg.get("cooldown_seconds") or self._alert_cooldown
        matched = self._filter_cooldown(message.chat_id, matched, cooldown, now)
        if not matched:
            return

        members_enabled = group_cfg.get("members_enabled", False)
        if not members_enabled and not await self._is_admin(message, now):
            return

        # Re-check after the permission await, then reserve with no await in between so
        # concurrent handlers see the cooldown. Released below if the push fails.
        matched = self._filter_cooldown(message.chat_id, matched, cooldown, now)
        if not matched:
            return
        reserved: dict[tuple[int, str], float | None] = {}
        if cooldown:
            for kw in matched:
                key = (message.chat_id, kw)
                reserved[key] = self._alert_last_sent.get(key)
                self._alert_last_sent[key] = now

        sender_name = getattr(message, "post_author", "") or ""
        if not sender_name and message.sender:
            sender_name = getattr(message.sender, "first_name", "") or str(message.sender_id)

        sender_label = sender_name if members_enabled else f"{sender_name} (管理员)"
        alert_text = (
            f"🔔 实时告警\n\n"
            f"群组: {group_name}\n"
            f"发送者: {sender_label}\n"
            f"关键词: {', '.join(matched)}\n\n"
            f"消息内容:\n{text[:500]}"
        )

        try:
            await self._alert_callback(alert_text)
        except Exception as e:
            self._release_cooldown(reserved)
            logger.error(f"Alert send failed: {e}")
            return
        try:
            await self._db.insert_alert(
                group_id=message.chat_id,
                group_name=group_name,
                sender_id=message.sender_id,
                sender_name=sender_name,
                keywords=", ".join(matched),
                message_text=text[:500],
            )
        except Exception as e:
            logger.error(f"Alert record failed after push: {e}")

    def _filter_cooldown(self, chat_id: int, matched: list[str], cooldown: int, now: float) -> list[str]:
        """Drops keywords still inside their (group, keyword) cooldown window, logging suppressions."""
        if not cooldown:
            return matched
        cooling = [kw for kw in matched if now - self._alert_last_sent.get((chat_id, kw), 0) < cooldown]
        if cooling:
            logger.info(f"Alert suppressed by cooldown group={chat_id} keywords={cooling} cooldown={cooldown}s")
        return [kw for kw in matched if kw not in cooling]

    def _release_cooldown(self, reserved: dict[tuple[int, str], float | None]) -> None:
        """Restores cooldown stamps reserved for an alert that was not sent."""
        for key, previous in reserved.items():
            if previous is None:
                self._alert_last_sent.pop(key, None)
            else:
                self._alert_last_sent[key] = previous

    async def _is_admin(self, message, now: float) -> bool:
        """Returns whether the sender is a group admin/creator, cached for 5 minutes.

        FloodWait or permission errors return False so the alert is skipped.
        """
        cache_key = (message.chat_id, message.sender_id)
        cached = self._admin_cache.get(cache_key)
        if cached and (now - cached[1]) < 300:
            return cached[0]

        try:
            perms = await self._client.get_permissions(message.chat_id, message.sender_id)
            is_admin = perms.is_admin or perms.is_creator
        except FloodWaitError as e:
            logger.warning(f"FloodWait {e.seconds}s on permission check, skipping alert")
            return False
        except Exception as e:
            logger.debug(f"Permission check failed for {message.sender_id}: {e}")
            return False
        if len(self._admin_cache) >= self._admin_cache_max:
            expired = [k for k, (_, ts) in self._admin_cache.items() if now - ts >= 300]
            for k in expired:
                del self._admin_cache[k]
            if len(self._admin_cache) >= self._admin_cache_max:
                oldest_key = min(self._admin_cache, key=lambda k: self._admin_cache[k][1])
                del self._admin_cache[oldest_key]
        self._admin_cache[cache_key] = (is_admin, now)
        return is_admin

    def _register_handler(self) -> None:
        """Registers the Telethon NewMessage event handler."""
        @self._client.on(events.NewMessage)
        async def handler(event):
            """Filters incoming messages to active groups and delegates to _process_message."""
            await self._ready.wait()
            chat = await event.get_chat()
            if not isinstance(chat, (Channel, Chat)):
                return
            chat_id = event.chat_id
            active_groups = await self._db.get_active_groups()
            active_ids = {g["group_id"] for g in active_groups}
            if chat_id not in active_ids:
                return
            group_name = getattr(chat, "title", None) or str(chat_id)
            video_cfg = self._video_configs.get(chat_id)
            if video_cfg and video_cfg["enabled"] and self._is_video(event.message):
                self._schedule_video(event.message, group_name, video_cfg)
            await self._process_message(event.message, group_name)

    @staticmethod
    def _is_video(message) -> bool:
        """True for videos, round videos and video files; GIFs, video stickers and link previews excluded."""
        # Media is checked first: service messages from history polling carry no media.
        if not isinstance(getattr(message, "media", None), MessageMediaDocument):
            return False
        file = message.file
        if not file or message.gif or message.sticker:
            return False
        return (file.mime_type or "").startswith("video/")

    def _schedule_video(self, message, group_name: str, cfg: dict) -> bool:
        """Starts one archive task per video, whichever of push or poll sees it first."""
        key = (message.chat_id, message.id)
        # _running is checked here, after the callers' awaits, so stop() can't miss a task created mid-shutdown.
        if not self._running or key in self._video_seen:
            return False
        task = asyncio.create_task(self._archive_video(message, group_name, cfg))
        self._video_seen[key] = task
        # An in-flight key stays: evicting it would let a rescan pass the DB check and forward twice.
        while len(self._video_seen) > VIDEO_SEEN_MAX:
            oldest = next(iter(self._video_seen))
            if not self._video_seen[oldest].done():
                break
            del self._video_seen[oldest]
        self._video_tasks.add(task)
        task.add_done_callback(self._video_tasks.discard)
        return True

    async def _video_poll_worker(self) -> None:
        """Re-reads recent history of video-archive groups so videos missing from the update stream still get saved.

        Telethon drops buffered channel updates on PersistentTimestampOutdatedError, so pushes alone can lose videos.
        """
        cursors: dict[int, int] = {}
        while self._running:
            try:
                await self._poll_videos(cursors)
            except FloodWaitError as e:
                # Waits up to flood_sleep_threshold are slept inside Telethon; only longer ones land here.
                logger.warning(f"Video poll FloodWait {e.seconds}s, pausing poll")
                await asyncio.sleep(max(e.seconds, VIDEO_POLL_INTERVAL))
                continue
            except Exception as e:
                logger.exception(f"Video poll crashed: {type(e).__name__}: {e}")
            await asyncio.sleep(VIDEO_POLL_INTERVAL)

    async def _poll_videos(self, cursors: dict[int, int]) -> None:
        """Schedules videos newer than each group's poll cursor; only the poller advances its cursors.

        Pushed messages never move a cursor, so a delivered message can't hide a dropped video before it.
        """
        names = {g["group_id"]: g["group_name"] for g in await self._db.get_active_groups()}
        enabled = {gid for gid, c in self._video_configs.items() if c["enabled"] and gid in names}
        for gid in set(cursors) - enabled:
            del cursors[gid]
        for gid in enabled:
            tag = f"group={names[gid]!r}({gid})"
            try:
                if gid not in cursors:
                    latest = await self._client.get_messages(gid, limit=1)
                    if latest:
                        cursors[gid] = latest[0].id
                        logger.info(f"Video poll baseline {tag} msg={cursors[gid]}")
                    else:
                        logger.warning(f"Video poll baseline {tag}: history empty, retrying next tick")
                    continue
                messages = await self._client.get_messages(
                    gid, min_id=cursors[gid], limit=VIDEO_POLL_LIMIT, reverse=True
                )
            except FloodWaitError:
                raise
            except Exception as e:
                logger.warning(f"Video poll failed {tag} cursor={cursors.get(gid)}: {type(e).__name__}: {e}")
                continue
            if not messages:
                continue
            cursors[gid] = messages[-1].id
            if len(messages) >= VIDEO_POLL_LIMIT:
                logger.info(f"Video poll backlog {tag}: {len(messages)} messages, cursor now {cursors[gid]}")
            cfg = self._video_configs.get(gid)
            if not cfg or not cfg["enabled"]:
                continue
            for message in messages:
                if self._is_video(message) and self._schedule_video(message, names[gid], cfg):
                    logger.info(
                        f"Video found by poll before push {tag} msg={message.id} "
                        f"age={self._message_age(message):.1f}s"
                    )

    def _video_skip_reason(self, message, cfg: dict) -> str | None:
        """Returns why a video should not be archived, or None to archive it."""
        size_mb = (message.file.size or 0) / 1048576
        if cfg["max_mb"] and size_mb > cfg["max_mb"]:
            return f"size {size_mb:.1f}MB > limit {cfg['max_mb']}MB"
        if cfg["times"]:
            local = message.date.astimezone(self._tz)
            minute = local.hour * 60 + local.minute
            if not any((minute - start) % 1440 < cfg["window_minutes"] for start in cfg["times"]):
                return f"sent at {local:%H:%M}, outside {cfg['times_raw']} +{cfg['window_minutes']}min"
        return None

    async def _archive_video(self, message, group_name: str, cfg: dict) -> None:
        """Forwards a video to Saved Messages so it survives a later recall.

        Groups with "restrict saving content" reject forwards; those videos are
        downloaded and re-uploaded instead.
        """
        size_mb = (message.file.size or 0) / 1048576
        tag = f"group={group_name!r}({message.chat_id}) msg={message.id} size={size_mb:.1f}MB"
        try:
            skip = self._video_skip_reason(message, cfg)
            if not skip and message.sender_id and await self._db.is_sender_blocked(message.sender_id):
                skip = "sender blocked"
            if not skip and await self._db.is_video_archived(message.chat_id, message.id):
                skip = "already archived"
            if skip:
                logger.info(f"Video skipped {tag}: {skip}")
                return
            try:
                async with self._video_forward_lock:
                    try:
                        result = await self._client.forward_messages("me", message)
                    except FloodWaitError as e:
                        # Above flood_sleep_threshold Telethon fails every queued forward instantly; wait once here.
                        logger.warning(f"Video forward FloodWait {e.seconds}s {tag}, waiting then retrying once")
                        await asyncio.sleep(e.seconds)
                        result = await self._client.forward_messages("me", message)
            except ChatForwardsRestrictedError:
                logger.info(f"Video forward restricted {tag}, falling back to download and re-upload")
                if await self._reupload_video(message, group_name, tag):
                    await self._db.mark_video_archived(message.chat_id, message.id)
                return
            except Exception as e:
                age = self._message_age(message)
                logger.warning(f"Video forward failed {tag} age={age:.1f}s: {type(e).__name__}: {e}")
                return
            if not result:
                logger.warning(f"Video forward returned empty result {tag}: {result!r}")
                return
            await self._db.mark_video_archived(message.chat_id, message.id)
            logger.info(f"Video archived to Saved Messages {tag} age={self._message_age(message):.1f}s")
        except Exception as e:
            logger.exception(f"Video archive crashed {tag}: {type(e).__name__}: {e}")

    @staticmethod
    def _message_age(message) -> float:
        """Seconds since the message was sent; shows how close an archive came to a timed deletion."""
        return time.time() - message.date.timestamp()

    async def _reupload_video(self, message, group_name: str, tag: str) -> bool:
        """Downloads a protected video into a temp dir beside the database and sends it to Saved Messages."""
        local = message.date.astimezone(self._tz)
        header = f"{group_name} · {local:%Y-%m-%d %H:%M}"
        # Caption cap is 1024 for non-premium; 1000 leaves room for UTF-16 surrogate pairs.
        caption = f"{header}\n{message.raw_text or ''}"[:1000].strip()
        ext = mimetypes.guess_extension(message.file.mime_type or "") or ".mp4"
        async with self._video_download_lock:
            started = time.monotonic()
            with tempfile.TemporaryDirectory(dir=Path(self._config.db_path).parent, prefix="video-") as tmp:
                try:
                    # Explicit name: telethon joins the uploader's filename onto a bare dir unsanitized.
                    path = await self._client.download_media(message, file=os.path.join(tmp, f"video{ext}"))
                except Exception as e:
                    elapsed = time.monotonic() - started
                    logger.warning(f"Video download failed {tag} after {elapsed:.0f}s: {type(e).__name__}: {e}")
                    return False
                if not path or not os.path.exists(path):
                    media = type(message.media).__name__
                    logger.warning(f"Video download returned no file {tag}: path={path!r} media={media}")
                    return False
                elapsed = time.monotonic() - started
                logger.info(f"Video downloaded {tag} bytes={os.path.getsize(path)} in {elapsed:.0f}s")
                try:
                    await self._client.send_file(
                        "me",
                        path,
                        caption=caption,
                        parse_mode=None,
                        attributes=message.document.attributes,
                        supports_streaming=True,
                    )
                except Exception as e:
                    logger.warning(f"Video re-upload failed {tag}: {type(e).__name__}: {e}")
                    return False
        logger.info(f"Video re-uploaded to Saved Messages {tag} in {time.monotonic() - started:.0f}s")
        return True

    async def _process_message(self, message, group_name: str) -> None:
        """Processes a single Telegram message: deduplicates, checks alerts, and persists it.

        If the database insert fails, the dedup hash is rolled back so the message
        can be retried on the next encounter.
        """
        if not message.text:
            return

        text = message.text.strip()
        if not text:
            return

        if message.sender_id and await self._db.is_sender_blocked(message.sender_id):
            return

        if self._filter_bots:
            sender = message.sender
            if sender is None and message.sender_id:
                try:
                    sender = await message.get_sender()
                except Exception as e:
                    logger.debug(f"Failed to get sender for bot check: {e}")
            if getattr(sender, "bot", False):
                return

        candidate_info = self._bio_candidate_reason(text)
        is_bio_candidate = candidate_info[0]
        if is_bio_candidate:
            try:
                await self._record_sender_observation(message, group_name, text, candidate_info)
            except Exception as e:
                logger.warning("Failed to record sender observation for %s: %s", message.sender_id, e)

        if not self._dedup.check_and_add(text):
            return

        await self._check_alert(message, group_name, text)

        biz_date = message.date.astimezone(self._tz).strftime("%Y-%m-%d")
        sender_id = message.sender_id
        sender = None
        if message.sender:
            sender = self._sender_display_name(message.sender, message.sender_id)

        inserted = await self._db.insert_message(
            group_id=message.chat_id,
            group_name=group_name,
            message_id=message.id,
            sender_id=sender_id,
            sender_name=sender,
            text=text,
            timestamp=int(message.date.timestamp()),
            biz_date=biz_date,
        )
        if not inserted:
            self._dedup.remove_hash(text)
            return

        if not is_bio_candidate:
            try:
                await self._record_sender_observation(message, group_name, text, candidate_info)
            except Exception as e:
                logger.warning("Failed to record sender observation for %s: %s", message.sender_id, e)

    def _current_biz_date(self) -> str:
        """Returns the current business date in YYYY-MM-DD format using the configured timezone."""
        return datetime.now(self._tz).strftime("%Y-%m-%d")

    async def stop(self) -> None:
        """Disconnects the Telegram client and stops the bot."""
        if not self._running:
            return
        self._running = False
        logger.info("Shutting down bot...")
        if self._bio_worker_task:
            self._bio_worker_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._bio_worker_task
            self._bio_worker_task = None
        if self._video_poll_task:
            self._video_poll_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._video_poll_task
            self._video_poll_task = None
        for task in list(self._video_tasks):
            task.cancel()
        await asyncio.gather(*self._video_tasks, return_exceptions=True)
        if self._client:
            await self._client.disconnect()
        logger.info("Bot stopped")

    async def fetch_messages_around(self, group_id: int, message_id: int, radius: int) -> list[dict]:
        """Fetches messages within a radius of a given message ID from Telegram.

        Raises RuntimeError on FloodWait to let the caller decide on retry timing.
        """
        try:
            entity = await self._client.get_entity(group_id)
            ids = list(range(max(1, message_id - radius), message_id + radius + 1))
            messages = await self._client.get_messages(entity, ids=ids)
        except FloodWaitError as e:
            logger.warning(f"FloodWait {e.seconds}s on fetch_messages_around")
            raise RuntimeError(f"Rate limited, retry after {e.seconds}s")
        result = []
        for msg in messages:
            if msg and msg.text:
                sender = ""
                if msg.sender:
                    sender = getattr(msg.sender, "first_name", "") or str(msg.sender_id)
                result.append({
                    "message_id": msg.id,
                    "sender_name": sender,
                    "text": msg.text,
                    "timestamp": int(msg.date.timestamp()),
                })
        return sorted(result, key=lambda m: m["message_id"])
