"""The weekly sprint report (issue #164): the week's numbers, one message.

The morning brief is an LLM's read of a day and the retro draft is prose at
sprint close; nothing told the team on the last working day what the week
did. This does — deterministic, no LLM, no persistence: every number is
measured over a window ending at ``until`` from the facts the Flow page,
the Sprint page's agent tile, the review-aging watchdog and the decision
queue already draw, so a failed push regenerates the same text.
"""

from datetime import date, datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.exec import decision_items
from app.config import settings, team_today
from app.models.agent_run import AgentRun
from app.models.sprint import Sprint
from app.models.task import Task
from app.models.task_status_event import TaskStatusEvent
from app.services.agent_analysis_service import AgentAnalysisService
from app.services.sprint_service import SprintService
from app.tasks.review_tasks import aged_reviews

_DAYS = 7
_BLOCKERS_SHOWN = 3


async def sprint_report_rows(db: AsyncSession, until: datetime | None = None) -> dict[str, Any]:
    """The week ending at ``until`` (now): ``None`` shares where nothing finished."""
    until = until or datetime.now(timezone.utc)
    this_start, last_start = until - timedelta(days=_DAYS), until - timedelta(days=2 * _DAYS)
    sprint = await SprintService(db).get_active_sprint()
    window = (
        TaskStatusEvent.to_status == "done",
        # flow_metrics' rule: a backfilled "done" carries the seed day, not a completion
        TaskStatusEvent.source != "backfill",
        TaskStatusEvent.changed_at < until,
    )
    done = (
        await db.execute(
            select(
                func.count(TaskStatusEvent.id)
                .filter(TaskStatusEvent.changed_at >= this_start)
                .label("this_week"),
                func.count(TaskStatusEvent.id)
                .filter(TaskStatusEvent.changed_at < this_start)
                .label("last_week"),
            ).where(*window, TaskStatusEvent.changed_at >= last_start)
        )
    ).one()
    finished = (
        select(TaskStatusEvent.task_id)
        .where(*window, TaskStatusEvent.changed_at >= this_start)
        .distinct()
    )
    finished_count, agent_done = (
        await db.execute(
            select(
                func.count(Task.id),
                # The Sprint page tile's key: a merged AgentRun, never autopilot_state
                func.count(Task.id).filter(
                    select(AgentRun.id)
                    .where(AgentRun.task_id == Task.id, AgentRun.status == "merged")
                    .exists()
                ),
            ).where(Task.id.in_(finished))
        )
    ).one()
    stuck = await aged_reviews(db, until)
    blockers = (await AgentAnalysisService(db).detect_blockers_data())["blockers"]
    waiting = await decision_items(db)
    return {
        "until": until,
        "sprint": _sprint_line(sprint, team_today(until)) if sprint else None,
        "done_this_week": int(done.this_week),
        "done_last_week": int(done.last_week),
        "finished_tasks": int(finished_count),
        "agent_done_tasks": int(agent_done),
        "agent_share": round(int(agent_done) / int(finished_count) * 100, 1)
        if finished_count
        else None,
        "review_threshold_days": settings.review_aging_days,
        "review_stuck": len(stuck),
        "review_oldest_days": stuck[0][2] if stuck else None,
        "blockers_total": len(blockers),
        "blockers": [b["description"] for b in blockers[:_BLOCKERS_SHOWN]],
        "waiting": len(waiting),
        "waiting_escalated": sum(1 for w in waiting if w.escalated),
        "waiting_oldest_hours": max(
            (int((until - (w.created_at or until)).total_seconds() // 3600) for w in waiting),
            default=None,
        ),
    }


def _sprint_line(sprint: Sprint, today: date) -> dict[str, Any]:
    """Name, goal and the day count off the team's calendar day (``team_today``)."""
    return {
        "name": sprint.name,
        "goal": sprint.goal,
        "day": (today - sprint.start_date).days + 1,
        "of": (sprint.end_date - sprint.start_date).days + 1,
        "ended_days_ago": max(0, (today - sprint.end_date).days),
    }


def quiet_week(rows: dict[str, Any]) -> bool:
    """Nothing done, nothing stuck, nothing waiting: the report has nothing to say (#193)."""
    return not any(rows[k] for k in ("done_this_week", "review_stuck", "blockers_total", "waiting"))


def render_sprint_report(rows: dict[str, Any]) -> str:
    """Plain text — one message for every transport (Telegram sends no parse_mode)."""
    today = team_today(rows["until"])
    sprint = rows["sprint"]
    header = f"📅 Weekly report {today - timedelta(days=_DAYS - 1):%d %b}–{today:%d %b}"
    if sprint is None:
        header += " — no active sprint"
    elif sprint["ended_days_ago"]:
        header += f" — {sprint['name']} (ended {sprint['ended_days_ago']}d ago)"
    else:
        header += f" — {sprint['name']} (day {sprint['day']} of {sprint['of']})"
    lines = [header]
    if sprint and sprint["goal"]:
        lines.append(f"Goal: {sprint['goal']}")
    delta = rows["done_this_week"] - rows["done_last_week"]
    trend = "→" if delta == 0 else ("↑" if delta > 0 else "↓")
    lines.append(
        f"✅ Done: {rows['done_this_week']} this week ({trend} vs {rows['done_last_week']} last week)"
    )
    share = rows["agent_share"]
    lines.append(
        f"🤖 Agent-merged: {rows['agent_done_tasks']} of {rows['finished_tasks']} finished"
        + (f" ({share}%)" if share is not None else "")
    )
    stuck = rows["review_stuck"]
    lines.append(
        f"👀 In review {rows['review_threshold_days']}+d: {stuck}"
        + (f" (oldest {rows['review_oldest_days']:.1f}d)" if stuck else "")
    )
    lines.append(
        f"🚧 Blockers: {rows['blockers_total']}"
        + (f" — {' · '.join(rows['blockers'])}" if rows["blockers"] else "")
    )
    waiting = rows["waiting"]
    lines.append(
        f"⏳ Waiting on you: {waiting}"
        + (
            f" ({rows['waiting_escalated']} escalated, oldest {rows['waiting_oldest_hours']}h)"
            if waiting
            else ""
        )
    )
    return "\n".join(lines)
