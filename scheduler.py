from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from config import Config
from database import Database
from summarizer import Summarizer

logger = logging.getLogger(__name__)


class SummaryScheduler:
    """Manages scheduled summary generation with retry and per-group cron support."""

    MAX_RETRIES = 3
    RETRY_DELAY_MINUTES = 5

    def __init__(
        self,
        config: Config,
        summarizer: Summarizer,
        db: Database | None = None,
        send_callback=None,
    ) -> None:
        """Initializes the scheduler with config, summarizer, database, and optional send callback."""
        self._config = config
        self._summarizer = summarizer
        self._db = db or summarizer._db
        self._send_callback = send_callback
        self._scheduler = AsyncIOScheduler(timezone=ZoneInfo(config.tz))
        self._tz = ZoneInfo(config.tz)
        self._reload_lock = asyncio.Lock()

    def start(self) -> None:
        """Starts the APScheduler and schedules an immediate job reload."""
        if not self._scheduler.running:
            self._scheduler.start()
        self._scheduler.add_job(
            self.reload_jobs,
            "date",
            run_date=datetime.now(self._tz),
            id="summary:reload",
            replace_existing=True,
        )
        logger.info("Scheduler started")

    @staticmethod
    def validate_cron(expr: str, timezone: ZoneInfo) -> CronTrigger:
        """Parses a cron expression into a CronTrigger for the given timezone."""
        return CronTrigger.from_crontab(expr, timezone=timezone)

    def _job_options(self) -> dict:
        """Returns default APScheduler job options for summary jobs."""
        return {
            "replace_existing": True,
            "max_instances": 1,
            "coalesce": True,
            "misfire_grace_time": 300,
        }

    async def reload_jobs(self) -> None:
        """Reloads all summary jobs from the database, replacing existing ones."""
        async with self._reload_lock:
            for job in self._scheduler.get_jobs():
                if job.id == "summary:global" or job.id.startswith("summary:group:"):
                    self._scheduler.remove_job(job.id)

            await self._reload_jobs_inner()

    async def _reload_jobs_inner(self) -> None:
        """Reads global and per-group cron settings from the database and registers corresponding scheduler jobs."""
        global_cron = await self._db.get_setting("summary_cron", self._config.summary_cron)
        try:
            global_trigger = self.validate_cron(global_cron, self._tz)
        except ValueError as e:
            logger.error(f"Invalid global summary cron {global_cron!r}: {e}")
            global_cron = self._config.summary_cron or "0 22 * * *"
            global_trigger = self.validate_cron(global_cron, self._tz)

        self._scheduler.add_job(
            self._run_global_summary,
            trigger=global_trigger,
            id="summary:global",
            **self._job_options(),
        )

        custom_groups = await self._db.get_custom_cron_groups()
        for group in custom_groups:
            group_id = group["group_id"]
            cron_expr = group["summary_cron"]
            try:
                trigger = self.validate_cron(cron_expr, self._tz)
            except ValueError as e:
                logger.error(f"Invalid group summary cron for {group['group_name']} ({group_id}): {e}")
                continue
            self._scheduler.add_job(
                self._run_group_summary,
                trigger=trigger,
                args=[group_id],
                id=f"summary:group:{group_id}",
                **self._job_options(),
            )

        logger.info(f"Summary jobs loaded: global={global_cron}, custom_groups={len(custom_groups)}")

    async def _run_global_summary(self) -> None:
        """Triggers the global summary generation."""
        await self._attempt_global_summary(0, datetime.now(self._tz).strftime("%Y-%m-%d"))

    @staticmethod
    def _trigger_name(retry_count: int) -> str:
        """Returns the summary_tasks trigger label for an attempt."""
        return "scheduled" if retry_count == 0 else "retry"

    async def _attempt_global_summary(self, retry_count: int, biz_date: str) -> None:
        """Runs the global summary for all default-cron groups on biz_date, retrying on failure.

        Groups whose LLM call failed count as a failed attempt; the retry only reruns them
        because run_daily_summary skips groups that already have a summary. biz_date is fixed
        by the first attempt so a retry after midnight still summarizes the original day.
        """
        task_id = await self._db.start_summary_task(
            "global", self._trigger_name(retry_count), retry_count, biz_date=biz_date, biz_period="daily"
        )
        summary_count = 0
        try:
            groups = await self._db.get_default_cron_groups()
            if not groups:
                logger.info("Global summary skipped: no default-cron active groups")
                await self._db.finish_summary_task(task_id, "skipped", error="no default-cron active groups")
                return

            group_ids = [g["group_id"] for g in groups]
            results = await self._summarizer.run_daily_summary(
                group_ids=group_ids, biz_date=biz_date, skip_existing=True
            )
            summary_count = len(results["groups"])
            report = self._summarizer.format_report(results)

            await self._send_report(report, bool(results["groups"]))
            logger.info(f"Summary complete: {summary_count} groups, {len(results['failed'])} failed")
            if results["errors"]:
                raise RuntimeError(f"{len(results['errors'])} groups failed: " + "; ".join(results["errors"]))
            await self._db.finish_summary_task(task_id, "success", summary_count)

        except Exception as e:
            next_run_at = await self._schedule_retry("global", retry_count, e, biz_date)
            await self._db.finish_summary_task(task_id, "failed", summary_count, _error_text(e), next_run_at)

    async def _run_group_summary(self, group_id: int) -> None:
        """Triggers summary generation for a single group."""
        await self._attempt_group_summary(group_id, 0)

    async def _attempt_group_summary(self, group_id: int, retry_count: int) -> None:
        """Runs an incremental summary for the specified group, retrying on failure."""
        task_id = await self._db.start_summary_task(
            f"group:{group_id}", self._trigger_name(retry_count), retry_count, group_id=group_id
        )
        try:
            result = await self._summarizer.run_incremental_summary(group_id)
            if not result:
                logger.info(f"Group summary skipped: group_id={group_id}")
                await self._db.finish_summary_task(
                    task_id, "skipped", error="no new messages, fewer than 5, or period already summarized"
                )
                return

            report = self._summarizer.format_incremental_report(result)
            await self._send_report(report, True)
            logger.info(f"Group summary complete: group_id={group_id}")
            await self._db.finish_summary_task(task_id, "success", 1)
        except Exception as e:
            next_run_at = await self._schedule_retry(f"group:{group_id}", retry_count, e)
            await self._db.finish_summary_task(task_id, "failed", 0, _error_text(e), next_run_at)

    async def _send_report(self, report: str, has_groups: bool) -> None:
        """Sends the summary report via the configured callback if Telegram push is enabled."""
        if not self._send_callback or not has_groups:
            return
        tg_push = await self._db.get_setting(
            "tg_push_enabled",
            str(self._config.tg_push_enabled).lower(),
        )
        if tg_push.lower() not in ("false", "0", "no"):
            await self._send_callback(report)

    async def _schedule_retry(
        self, scope: str, retry_count: int, error: Exception, biz_date: str | None = None
    ) -> int | None:
        """Schedules a retry for a failed summary job if retries remain. Returns the retry timestamp."""
        next_retry = retry_count + 1
        logger.error(f"Summary failed scope={scope} attempt={next_retry}: {_error_text(error)}")

        if next_retry >= self.MAX_RETRIES:
            logger.error(f"Summary retries exhausted scope={scope} after {next_retry} attempts")
            return None

        if scope == "global":
            func = self._attempt_global_summary
            args = [next_retry, biz_date]
        else:
            group_id = int(scope.split(":", 1)[1])
            func = self._attempt_group_summary
            args = [group_id, next_retry]

        run_date = datetime.now(self._tz) + timedelta(minutes=self.RETRY_DELAY_MINUTES)
        self._scheduler.add_job(
            func,
            "date",
            run_date=run_date,
            args=args,
            id=f"summary:retry:{scope}:{next_retry}",
            replace_existing=True,
        )
        logger.info(f"Retry scheduled scope={scope} in {self.RETRY_DELAY_MINUTES} minutes")
        return int(run_date.timestamp())

    def next_run_times(self) -> dict[str, int]:
        """Returns next fire timestamps of summary jobs keyed by job id."""
        # Jobs added before the scheduler starts have no next_run_time attribute yet.
        return {
            job.id: int(job.next_run_time.timestamp())
            for job in self._scheduler.get_jobs()
            if job.id.startswith("summary:") and getattr(job, "next_run_time", None)
        }

    async def trigger_now(
        self,
        group_ids: list[int] | None = None,
        biz_date: str | None = None,
        biz_period: str | None = None,
        progress: dict | None = None,
    ) -> dict:
        """Triggers an immediate summary for the specified groups or all groups, recording a manual task."""
        group_id = group_ids[0] if group_ids and len(group_ids) == 1 else None
        task_id = await self._db.start_summary_task(
            "manual", "manual", group_id=group_id, biz_date=biz_date, biz_period=biz_period
        )
        try:
            results = await self._summarizer.run_daily_summary(
                group_ids, biz_date, biz_period=biz_period or "daily", progress=progress
            )
        except Exception as e:
            await self._db.finish_summary_task(task_id, "failed", error=_error_text(e))
            raise
        summary_count = len(results["groups"])
        if results["errors"]:
            await self._db.finish_summary_task(task_id, "failed", summary_count, "; ".join(results["errors"]))
        else:
            await self._db.finish_summary_task(task_id, "success", summary_count)
        return results

    def stop(self) -> None:
        """Shuts down the scheduler immediately without waiting for running jobs."""
        self._scheduler.shutdown(wait=False)


def _error_text(error: Exception) -> str:
    """Formats an exception with its type for durable task records."""
    return f"{type(error).__name__}: {error}"[:1000]
