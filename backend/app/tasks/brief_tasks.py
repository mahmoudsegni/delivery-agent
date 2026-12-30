"""Celery tasks for the morning brief: scheduled generation + Webex/Telegram/Slack push.

Same pattern as the standup/confidence tasks — sync Celery task →
``asyncio.run(_worker())`` → per-task ``create_task_session()``. Both tasks run
on the ``default`` queue, i.e. the main worker (which has the GROQ, WEBEX,
TELEGRAM and SLACK env). ``generate`` is idempotent per date, so an autoretry after a
failed push re-sends the same brief instead of writing a second one.
``push_text`` is the shared team-channel push: the standup executor posts the
approved digest through it too.
"""

import asyncio
import logging
from typing import Any

from celery import Task

from app.config import settings
from app.integrations.slack_client import SlackClient
from app.integrations.telegram_client import TelegramClient
from app.integrations.webex_client import WebexClient
from app.models.brief import Brief
from app.services.brief_service import BriefService
from app.services.sprint_report_service import quiet_week, render_sprint_report, sprint_report_rows
from app.tasks.celery_app import celery_app
from app.tasks.db import create_task_session

logger = logging.getLogger(__name__)


def _webex_targets() -> list[str]:
    """Configured Webex brief recipients: room ids and/or person emails."""
    return [t.strip() for t in settings.webex_brief_targets.split(",") if t.strip()]


def _telegram_targets() -> list[str]:
    """Configured Telegram brief chats: the id from /start, or -100… group/channel ids."""
    return [t.strip() for t in settings.telegram_brief_chat_id.split(",") if t.strip()]


async def push_text(text: str, telegram_text: str) -> dict:
    """Send ``text`` to the team's brief rooms on every transport; skip when none.

    Webex gets ``text`` (markdown), Telegram gets ``telegram_text`` (plain),
    Slack gets ``BriefService.to_slack_text(text)``.
    Webex stays fail-loud (a raise triggers the task's autoretry) and goes first,
    so a Webex failure never leaves the others double-sent on retry. Telegram and
    Slack are fail-soft: a failure after a Webex success must not raise, or the
    autoretry would re-send to Webex — log and record it instead.
    """
    webex_targets = _webex_targets() if settings.webex_bot_token else []
    telegram_targets = _telegram_targets() if settings.telegram_bot_token else []
    slack_channel = settings.slack_brief_channel if settings.slack_bot_token else ""
    if not webex_targets and not telegram_targets and not slack_channel:
        return {"pushed": 0, "skipped": "no brief target configured"}
    counts = {"telegram": 0, "webex": 0, "slack": 0}
    failed: list[str] = []
    if webex_targets:
        webex = WebexClient(settings.webex_bot_token, base_url=settings.webex_api_base)
        for target in webex_targets:
            await webex.send(target, text)
            counts["webex"] += 1
    if telegram_targets:
        telegram = TelegramClient(settings.telegram_bot_token)
        for chat_id in telegram_targets:
            try:
                await telegram.send_message(chat_id, telegram_text)
                counts["telegram"] += 1
            except Exception as exc:  # ponytail: a half-sent brief is not retried per transport — add per-target tracking if pushes start failing in bursts
                logger.warning("Brief push to Telegram chat %s failed: %s", chat_id, exc)
                failed.append(f"telegram: {chat_id}: {exc}")
    if slack_channel:
        slack = SlackClient(settings.slack_bot_token)
        try:
            await slack.post_message(slack_channel, BriefService.to_slack_text(text))
            counts["slack"] += 1
        except Exception as exc:
            logger.warning("Brief push to Slack channel %s failed: %s", slack_channel, exc)
            failed.append(f"slack: {slack_channel}: {exc}")
    return {"pushed": counts["telegram"] + counts["webex"] + counts["slack"], **counts, "failed": failed}


async def _generate_and_push() -> dict:
    async with create_task_session() as session:
        brief = await BriefService(session).generate()
        await session.commit()
        brief_id = brief.id
        quiet = bool((brief.content or {}).get("quiet"))
        texts = (BriefService.to_webex_markdown(brief), BriefService.to_telegram_text(brief))
    if quiet:  # the weekly report's rule (quiet_week): if there is nothing to say, say nothing
        logger.info("Morning brief %s withheld: nothing done, decided, pending or out", brief_id)
        return {"brief_id": brief_id, "skipped": "quiet"}
    push = await push_text(*texts)
    return {"brief_id": brief_id, **push}


async def _push_brief(brief_id: str) -> dict:
    async with create_task_session() as session:
        brief = await session.get(Brief, brief_id)
        if brief is None:
            return {"brief_id": brief_id, "error": "brief not found"}
        texts = (BriefService.to_webex_markdown(brief), BriefService.to_telegram_text(brief))
    push = await push_text(*texts)
    return {"brief_id": brief_id, **push}


@celery_app.task(
    bind=True, max_retries=2, autoretry_for=(Exception,), retry_backoff=True
)
def generate_morning_brief(self: Task) -> dict:
    """Beat-triggered: generate today's brief and push it to Webex/Telegram/Slack inline."""
    logger.info("Generating morning brief")
    return asyncio.run(_generate_and_push())


async def _sprint_report() -> dict[str, Any]:
    async with create_task_session() as session:
        rows = await sprint_report_rows(session)
    text = render_sprint_report(rows)
    if quiet_week(rows):  # AutoScout24 Nex's rule: if there is nothing to say, say nothing
        logger.info("Weekly sprint report withheld: nothing done, stuck or waiting this week")
        return {"skipped": "quiet", "report": text}
    push = await push_text(text, text)  # plain text reads the same on every transport
    return {"report": text, **push}


@celery_app.task(bind=True, max_retries=2, autoretry_for=(Exception,), retry_backoff=True)
def generate_sprint_report(self: Task) -> dict[str, Any]:
    """Beat-triggered (``SPRINT_REPORT_CRON``): the week's numbers, pushed like the brief."""
    logger.info("Generating weekly sprint report")
    return asyncio.run(_sprint_report())


@celery_app.task(
    bind=True, max_retries=2, autoretry_for=(Exception,), retry_backoff=True
)
def push_brief_to_chat(self: Task, brief_id: str) -> dict:
    """Push an already-generated brief (the synchronous /briefs/generate path)."""
    logger.info("Pushing brief %s to Webex/Telegram/Slack", brief_id)
    return asyncio.run(_push_brief(brief_id))
