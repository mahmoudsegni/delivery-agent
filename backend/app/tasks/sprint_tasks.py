"""Celery task: DM when the active sprint's on-time probability drops (issue #63)."""

import asyncio
from datetime import date

from sqlalchemy import select

from app.config import settings
from app.integrations.standup_state import get_redis
from app.integrations.telegram_client import TelegramClient
from app.models.team import TeamMember
from app.services.forecast_service import forecast
from app.services.sprint_service import SprintService
from app.tasks.celery_app import celery_app
from app.tasks.db import create_task_session

# Episode TTL: a sprint stuck at risk for 30+ days re-alerts once a month.
_EPISODE_TTL = 30 * 24 * 3600


async def check_sprint_risk() -> dict:
    """DM Telegram-linked members when the active sprint's forecast turns risky (once per risk episode)."""
    if settings.sprint_risk_threshold <= 0:
        return {"skipped": "disabled"}

    async with create_task_session() as session:
        sprint = await SprintService(session).get_active_sprint()
        if sprint is None:
            return {"skipped": "no_active_sprint"}

        payload = await forecast(session, sprint.id)
        if payload.get("done") or "on_time_probability" not in payload:
            # Thin history: the forecast refuses to project — never alert on that.
            return {"skipped": "no_projection"}

        prob = round(payload["on_time_probability"] * 100)
        redis = get_redis()
        try:
            key = f"sprint_risk:{sprint.id}"
            if prob >= settings.sprint_risk_threshold:
                await redis.delete(key)  # recovery: next risk episode alerts again
                return {"status": "ok", "on_time_probability": prob}

            if await redis.get(key):
                return {"status": "at_risk", "alerted": False}  # already alerted

            members = (
                await session.execute(
                    select(TeamMember).where(TeamMember.telegram_chat_id.is_not(None))
                )
            ).scalars()
            days_left = (sprint.end_date - date.today()).days
            text = (
                f"⚠️ Sprint \"{sprint.name}\" at risk: {prob}% on-time · "
                f"p50 {payload['p50_days']}d vs {days_left}d left"
                " — /forecast for the numbers"
            )
            sent = 0
            if settings.telegram_bot_token:
                client = TelegramClient(settings.telegram_bot_token)
                for member in members:
                    await client.send_message(member.telegram_chat_id, text)
                    sent += 1
            await redis.set(key, "1", ex=_EPISODE_TTL)
            return {"status": "at_risk", "alerted": True, "sent": sent,
                    "on_time_probability": prob}
        finally:
            await redis.aclose()


# No autoretry: a failed tick (DB/Redis down) retries naturally on the next
# beat run, and retrying a half-sent alert would re-DM members.
@celery_app.task()
def check_sprint_risk_task() -> dict:
    """Beat job: DM members when the active sprint's on-time probability is low."""
    return asyncio.run(check_sprint_risk())
