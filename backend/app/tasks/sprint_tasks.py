"""Celery tasks: sprint watchdogs — DM when the active sprint's forecast turns
risky and draft its recovery cut (issues #63, #209); draft a scope-cut proposal
when its scope creep crosses the threshold (issue #92)."""

import asyncio
from uuid import UUID

from app.config import settings, team_today
from app.integrations.notify import notify_members
from app.integrations.standup_state import get_redis
from app.services.dashboard_service import DashboardService
from app.services.forecast_service import forecast
from app.services.sprint_service import SprintService
from app.tasks.celery_app import celery_app
from app.tasks.db import create_task_session

# Episode TTL: a sprint stuck at risk for 30+ days re-alerts once a month.
_EPISODE_TTL = 30 * 24 * 3600


async def check_sprint_risk() -> dict:
    """DM members when the active sprint's forecast turns risky (once per risk episode),
    drafting a recovery cut first when the sprint has none yet."""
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

            days_left = (sprint.end_date - team_today()).days
            # One automatic cut a sprint (the creep check may have drafted one —
            # has_scope_cut is the marker), committed BEFORE the DM so a failed DM
            # retries next tick without drafting twice. A median that fits the window
            # has nothing to cut: the DM goes out alone.
            service = SprintService(session)
            proposal = None
            if not await service.has_scope_cut(UUID(sprint.id)):  # the column is a str
                try:
                    proposal = await service.draft_recovery_cut(UUID(sprint.id), payload)
                except ValueError:
                    pass
                else:
                    await session.commit()
            plan = (
                f" — recovery cut #{proposal.id[:8]} drafted: /approve #{proposal.id[:8]} to defer"
                if proposal
                else ""
            )
            text = (
                f"⚠️ Sprint \"{sprint.name}\" at risk: {prob}% on-time · "
                f"p50 {payload['p50_days']}d vs {days_left}d left"
                f"{plan} — /forecast for the numbers"
            )
            notified = await notify_members(session, text)
            await redis.set(key, "1", ex=_EPISODE_TTL)
            return {"status": "at_risk", "alerted": True, **notified,
                    "on_time_probability": prob}
        finally:
            await redis.aclose()


# No autoretry: a failed tick (DB/Redis down) retries naturally on the next
# beat run, and retrying a half-sent alert would re-DM members.
@celery_app.task()
def check_sprint_risk_task() -> dict:
    """Beat job: DM members when the active sprint's on-time probability is low."""
    return asyncio.run(check_sprint_risk())


async def check_scope_creep() -> dict:
    """Draft a scope_cut proposal when the active sprint's unplanned share crosses
    SCOPE_CREEP_THRESHOLD — once per sprint, the proposal row is the marker."""
    if settings.scope_creep_threshold <= 0:
        return {"skipped": "disabled"}

    async with create_task_session() as session:
        service = SprintService(session)
        sprint = await service.get_active_sprint()
        if sprint is None:
            return {"skipped": "no_active_sprint"}

        investment = await DashboardService(session).investment_profile(str(sprint.id))
        share = investment.unplanned_share or 0
        if share < settings.scope_creep_threshold:
            return {"status": "ok", "unplanned_share": share}

        # ponytail: one automatic proposal per sprint — a second wave of creep is
        # visible on the tile; re-draft by hand with POST /sprints/{id}/scope-cut
        if await service.has_scope_cut(sprint.id):
            return {"status": "over", "alerted": False}
        proposal = await service.draft_scope_cut(sprint.id)
        await session.commit()
        return {"status": "over", "alerted": True, "proposal_id": proposal.id,
                "unplanned_share": share}


# No autoretry (as the risk task): has_scope_cut already keeps a retry from drafting twice.
@celery_app.task()
def check_scope_creep_task() -> dict:
    """Beat job: draft a scope_cut proposal when the active sprint's scope creep is over threshold."""
    return asyncio.run(check_scope_creep())
