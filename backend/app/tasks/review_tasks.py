"""Celery task: the review-aging watchdog — DM once a day while work items sit
in ``review`` for REVIEW_AGING_DAYS or more (issue #149: LinearB / Jellyfish's
"review responsiveness", as a nudge instead of a chart)."""

import asyncio
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.integrations.notify import notify_members
from app.integrations.standup_state import get_redis
from app.models.task import Task
from app.models.task_status_event import TaskStatusEvent
from app.services.agent_analysis_service import item_ref
from app.tasks.celery_app import celery_app
from app.tasks.db import create_task_session

_ALERT_KEY = "review_aging_alert"
_ROW_CAP = 5


async def aged_reviews(db: AsyncSession, now: datetime) -> list[tuple[str, str, float]]:
    """Items still in review past REVIEW_AGING_DAYS — ``(ref, title, days)``, oldest first.

    The watchdog's list and the weekly report's count (issue #164) share the
    rule. ``entered`` is the latest move INTO review per item still there —
    one grouped query, no window: an item that has waited 100 days is the one
    the Flow page's 90-day window would drop, and it is the one to name.
    """
    rows = (
        await db.execute(
            select(Task, func.max(TaskStatusEvent.changed_at).label("entered"))
            .join(TaskStatusEvent, TaskStatusEvent.task_id == Task.id)
            .where(Task.status == "review", TaskStatusEvent.to_status == "review")
            .group_by(Task.id)
        )
    ).all()
    return sorted(
        (
            (item_ref(task), task.title, (now - entered).total_seconds() / 86400)
            for task, entered in rows
            if (now - entered).days >= settings.review_aging_days
        ),
        key=lambda row: row[2],
        reverse=True,
    )


async def check_review_aging() -> dict[str, Any]:
    """DM the team once a day while items wait in review past the threshold."""
    if settings.review_aging_days <= 0:
        return {"skipped": "disabled"}

    now = datetime.now(timezone.utc)
    async with create_task_session() as session:
        stuck = await aged_reviews(session, now)
        if not stuck:
            return {"status": "ok", "stuck": 0}

        # SET ... EX 48h: the date marker rolls over by itself, and a daily
        # list that shrinks as reviews land is the point (not once per item).
        marker = now.date().isoformat()
        redis = get_redis()
        try:
            if await redis.get(_ALERT_KEY) == marker:
                return {"status": "aging", "alerted": False, "stuck": len(stuck)}

            listed = " · ".join(
                f"{ref} {title} ({round(days, 1)}d)" for ref, title, days in stuck[:_ROW_CAP]
            )
            more = f" · +{len(stuck) - _ROW_CAP} more" if len(stuck) > _ROW_CAP else ""
            noun = "item" if len(stuck) == 1 else "items"
            text = (
                f"👀 Review aging: {len(stuck)} {noun} in review "
                f"{settings.review_aging_days}+d — {listed}{more} — /flow for the board"
            )
            notified = await notify_members(session, text)
            await redis.set(_ALERT_KEY, marker, ex=48 * 3600)
            return {"status": "aging", "alerted": True, "stuck": len(stuck), **notified}
        finally:
            await redis.aclose()


# No autoretry (as the other watchdogs): the next beat run retries by itself.
@celery_app.task()
def check_review_aging_task() -> dict[str, Any]:
    """Beat job: DM members when work items have sat in review too long."""
    return asyncio.run(check_review_aging())
