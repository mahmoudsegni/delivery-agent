"""The read commands, shared by the Telegram bot and the Webex / Slack webhooks (#112, #125).

``run_command`` answers the deterministic, DB-only reads. Each transport owns
its own identity gate (Telegram: the chat is linked via ``/start``; Webex and
Slack: the sender's email) and calls this only once the caller is known. Mutating
and conversational commands (``/start``, ``/approve``, ``/reject``) stay in
``telegram_bot.py`` — on Slack the buttons decide and ``/skip``, ``/off``, ``/ask``
and ``/reset`` have twins in the webhook; on Webex the webhook answers every command
but ``/start`` (#134).
"""

from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.api.v1.dashboard import summarize_usage
from app.api.v1.exec import DecisionItem, _utc, decision_items
from app.config import settings
from app.models.confidence import ConfidenceSnapshot
from app.models.llm_call import LLMCall
from app.models.sprint import Sprint
from app.schemas.dashboard import TeamLoadRow
from app.services.agent_analysis_service import AgentAnalysisService
from app.services.brief_service import BriefService
from app.services.confidence_service import ConfidenceService
from app.services.dashboard_service import DashboardService
from app.services.forecast_service import forecast
from app.services.sprint_report_service import render_sprint_report, sprint_report_rows
from app.services.sprint_service import SprintNotFoundError, SprintService

READ_COMMANDS = frozenset(
    {"/status", "/confidence", "/forecast", "/blockers", "/groom", "/team", "/flow",
     "/usage", "/decisions", "/report"}
)

_HELP_TEXT = (
    "Commands:\n"
    "/start <code> — link this chat to your account\n"
    "/status — the latest morning brief\n"
    "/confidence — portfolio confidence at a glance\n"
    "/forecast — will the active sprint finish on time?\n"
    "/blockers — what's stuck right now (no LLM needed)\n"
    "/team — capacity vs assigned load this sprint (no LLM needed)\n"
    "/flow — cycle time, throughput, aging WIP (no LLM needed)\n"
    "/groom — backlog hygiene: stale, unestimated, unassigned, duplicate titles, unrefined, autopilot-skipped (no LLM needed)\n"
    "/usage — LLM spend, last 7 days\n"
    "/decisions — what's waiting on you: pending approvals, escalations first\n"
    "/report — the week's numbers: done vs last week, agent share, review aging, blockers, waiting (no LLM needed)\n"
    "/approve <id> [reason] — approve a pending proposal (ids come from /decisions)\n"
    "/reject <id> <reason> — reject a pending proposal\n"
    "/skip <reason> — mark yourself out of today's standup\n"
    "/off <from> [<to>] [note] — your time off (today | tomorrow | YYYY-MM-DD); capacity, standups and the brief read it\n"
    "/ask <question> — free-text Q&A over the live snapshot (remembers the last few turns)\n"
    "/reset — clear /ask conversation memory\n"
    "Anything else (plain text) is your standup answer."
)

_SPRINT_CAP = 5


async def _fetch_confidence(
    session,
) -> tuple[float | None, list[tuple[Sprint, ConfidenceSnapshot | None]]]:
    """Portfolio headline + (active sprint, latest snapshot) pairs."""
    conf = ConfidenceService(session)
    portfolio = await conf.get_portfolio_confidence()
    sprints = (
        await session.execute(select(Sprint).where(Sprint.status == "active"))
    ).scalars().all()
    snaps = await conf.latest_snapshots_for([s.id for s in sprints])
    return portfolio, [(s, snaps.get(s.id)) for s in sprints]


def _render_confidence(
    portfolio: float | None, sprints: list[tuple[Sprint, ConfidenceSnapshot | None]]
) -> str:
    if portfolio is None:
        return "No confidence data yet — snapshots land nightly at 23:30."
    lines = [f"*Portfolio confidence: {portfolio:.0f}/100*", "*Active sprints:*"]
    for sprint, snap in sprints[:_SPRINT_CAP]:
        if snap is None:
            lines.append(f"• {sprint.name}: no snapshot yet")
            continue
        arrow = {"improving": "↑", "declining": "↓"}.get(
            (snap.factors or {}).get("direction", "steady"), "→"
        )
        lines.append(
            f"• {sprint.name}: {snap.confidence_value:.0f}/100"
            f" ({ConfidenceService.value_to_band(snap.confidence_value)} {arrow})"
        )
    if len(sprints) > _SPRINT_CAP:
        lines.append(f"+{len(sprints) - _SPRINT_CAP} more")
    return "\n".join(lines)


_TEAM_ROW_CAP = 20


async def _fetch_team_load(session) -> list[TeamLoadRow] | None:
    """Per-member load for the active sprint; None when no sprint is active."""
    sprint = await SprintService(session).get_active_sprint()
    if sprint is None:
        return None
    return await DashboardService(session).team_load(sprint.id)


def _render_team(rows: list[TeamLoadRow]) -> str:
    """Header + one line per member, over-allocated first, then by load %."""
    rows = [r for r in rows if r.capacity_hours or r.assigned_hours]

    def _key(r: TeamLoadRow):
        pct = (
            r.assigned_hours / r.capacity_hours
            if r.capacity_hours
            else (float("inf") if r.assigned_hours else 0.0)
        )
        return (0 if r.assigned_hours > r.capacity_hours else 1, -pct)

    rows = sorted(rows, key=_key)
    over = sum(1 for r in rows if r.assigned_hours > r.capacity_hours)
    lines = []
    for r in rows[:_TEAM_ROW_CAP]:
        pct = (
            f"{r.assigned_hours / r.capacity_hours:.0%}"
            if r.capacity_hours
            else "n/a"
        )
        flag = "⚠️ " if r.assigned_hours > r.capacity_hours else ""
        lines.append(
            f"{flag}{r.name} — {r.assigned_hours}/{r.capacity_hours}h ({pct})"
            f" · {r.open_points} pts open"
        )
    if len(rows) > _TEAM_ROW_CAP:
        lines.append(f"+{len(rows) - _TEAM_ROW_CAP} more")
    return "\n".join([f"👥 Team load — {over} over capacity"] + lines)[:4000]


_USAGE_DAYS = 7


async def _fetch_llm_usage(session) -> dict:
    """7-day LLM ledger summary via the shared dashboard aggregator."""
    rows = (
        await session.execute(
            select(LLMCall).where(
                LLMCall.created_at
                >= datetime.now(timezone.utc) - timedelta(days=_USAGE_DAYS)
            )
        )
    ).scalars().all()
    return summarize_usage(rows, _USAGE_DAYS, budget=settings.llm_daily_token_budget)


def _format_tokens(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def _render_usage(payload: dict) -> str:
    if not payload["calls"]:
        return "No LLM calls logged in the last 7 days."
    top = sorted(
        payload["by_feature"].items(),
        key=lambda kv: (-kv[1]["total_tokens"], kv[0]),  # tokens desc, name asc for determinism
    )[:3]
    tops = " · ".join(
        f"{name} {_format_tokens(stats['total_tokens'])}" for name, stats in top
    )
    reply = (
        f"LLM usage (7d): {payload['calls']} calls"
        f" · {payload['total_tokens']:,} tokens"
        f" · avg {payload['avg_latency_ms']}ms\ntop: {tops}"
    )
    budget = payload.get("daily_budget", 0)
    if budget > 0:
        today = payload.get("today_tokens", 0)
        reply += (
            f"\ntoday: {_format_tokens(today)}/{_format_tokens(budget)}"
            f" ({round(today / budget * 100)}%)"
        )
    return reply


_FLOW_WINDOW_DAYS = 30
_AGING_CAP = 5


def _render_flow(payload: dict) -> str:
    """One header line + worst-first aging WIP, from FlowMetrics.model_dump()."""
    if payload["cycle_time_p50"] is None and payload["history_starts"] is None:
        return "Not enough transition history yet — /flow needs completed items."
    segs = []
    if payload["cycle_time_p50"] is not None:
        segs.append(f"cycle p50 {payload['cycle_time_p50']}d")
    if payload["cycle_time_p85"] is not None:
        segs.append(f"p85 {payload['cycle_time_p85']}d")
    if payload["lead_time_p50"] is not None:
        segs.append(f"lead p50 {payload['lead_time_p50']}d")
    segs.append(f"{sum(b['count'] for b in payload['throughput'])} done")
    lines = [f"🌀 Flow ({payload['days']}d): " + " · ".join(segs)]
    waits = sorted(payload["stage_waits"], key=lambda w: w["p50_days"], reverse=True)[:3]
    if waits:
        lines.append(
            "⏱ Where the time goes: "
            + " · ".join(f"{w['status']} {w['p50_days']:.1f}d" for w in waits)
        )
    for item in payload["aging_wip"][:_AGING_CAP]:
        line = f"⏳ {item['title']} · {item['days_in_status']:.0f}d in {item['status']}"
        if item["assignee_name"]:
            line += f" · {item['assignee_name']}"
        lines.append(line)
    return "\n".join(lines)[:4000]


_DECISION_CAP = 8
_TYPE_LABEL = {
    "coding_pr": "PR",
    "autopilot_dispatch": "Agent work",
    "stale_blocker": "Stuck",
    "scope_cut": "Scope cut",
    "retro_digest": "Retro",
    "release_notes": "Release notes",
    "standup": "Standup",
    "sprint_planning": "Sprint plan",
    "blocker_detection": "Blockers",
    "release_management": "Release",
    "acceptance_drafts": "Backlog drafts",
}


def _decision_row(d: DecisionItem, now: datetime) -> str:
    """One queue row: escalation flag, type, summary, age — and the short id on decidable rows."""
    age = ""
    if d.created_at:
        hours = max(0, int((now - _utc(d.created_at)).total_seconds() // 3600))
        age = f" · {hours // 24}d" if hours >= 24 else f" · {hours}h"
    short = f" #{d.id[:8]}" if d.state == "pending_review" else ""
    # The sprint-risk watchdog's forecast-sized cut (#209) is a scope_cut by type;
    # the DM announcing it says "recovery cut", so the queue does too.
    label = (
        "Recovery cut"
        if d.type == "scope_cut" and d.created_by_agent == "risk-watch"
        else _TYPE_LABEL.get(d.type, d.type.replace("_", " "))
    )
    return f"{'⚠️ ' if d.escalated else ''}{label} {d.summary[:160]}{age}{short}"


def _render_decisions(items: list[DecisionItem], base_url: str, now: datetime) -> str:
    """Header counts pending_review; rows keep input order (escalations first).

    Pending rows carry the short ``#id`` that ``/approve`` and ``/reject`` take;
    approved rows (a PR awaiting merge) are not decidable from chat, so no id.
    """
    if not items:
        return "Nothing waiting on you 🎉"
    pending = sum(1 for d in items if d.state == "pending_review")
    lines = [f"📥 {pending} waiting on you"]
    lines += [_decision_row(d, now) for d in items[:_DECISION_CAP]]
    if len(items) > _DECISION_CAP:
        lines.append(f"+{len(items) - _DECISION_CAP} more")
    if base_url:
        lines.append(f"→ {base_url} — decide on the Proposals page or /approve|/reject <id>")
    return "\n".join(lines)[:4000]


def _render_forecast(sprint: Sprint, payload: dict) -> str:
    """One compact block from the forecast payload (see forecast_service)."""
    if payload.get("done"):
        return f"Sprint {sprint.name} is already done."
    if not payload.get("sufficient_history", True):
        return "Not enough throughput history yet — need 2+ active weeks."
    end = sprint.end_date.isoformat()
    return (
        f"🔮 {sprint.name} — {payload['remaining']} {payload['unit']} left, ends {end}\n"
        f"p50 {payload['p50_days']}d · p85 {payload['p85_days']}d · "
        f"{payload['on_time_probability']:.0%} odds by {end}"
    )


async def run_command(
    session, text: str, *, brief_text=BriefService.to_telegram_text
) -> str:
    """Answer ``/help`` or one of ``READ_COMMANDS``; the unknown-command line for the rest.

    ``brief_text`` renders ``/status`` for the transport asking: the default flattens
    links for Telegram and Webex shows it as is; Slack passes ``BriefService.to_slack_text``.

    ponytail: every other reply is Telegram-flavoured plain text (``*bold*`` is
    Slack mrkdwn too) and Webex shows it as-is.
    """
    command = text.split(maxsplit=1)[0].split("@")[0]
    if command == "/help":
        return _HELP_TEXT
    if command == "/status":
        brief = await BriefService(session).latest()
        return (
            "No brief yet — the morning brief lands at 08:00. "
            "Generate one from the Briefs page."
            if brief is None
            else brief_text(brief) + "\n\n— full history on the Briefs page."
        )
    if command == "/confidence":
        portfolio, sprints = await _fetch_confidence(session)
        return _render_confidence(portfolio, sprints)
    if command == "/forecast":
        sprint = await SprintService(session).get_active_sprint()
        if sprint is None:
            return "No active sprint to forecast."
        try:
            return _render_forecast(sprint, await forecast(session, sprint.id))
        except SprintNotFoundError:
            return "Sprint vanished."
    if command == "/blockers":
        data = await AgentAnalysisService(session).detect_blockers_data()
        s = data["summary"]
        lines = [
            f"[{b['severity']}] {b['item']} — {b['title']} · {b['type']}, {b['daysBlocked']}d ({b['member']})"
            for b in data["blockers"][:10]
        ]
        if not lines:
            return "Nothing stuck right now 🎉"
        header = (
            f"🚧 {s['totalBlockers']} stuck item(s) — "
            f"{s['critical']} high, {s['medium']} medium, {s['low']} low"
            + (f" ({data['sprint']})" if data["sprint"] else "")
        )
        return ("\n".join([header] + lines))[:4000]
    if command == "/groom":
        data = await AgentAnalysisService(session).grooming_data()
        s = data["summary"]
        lines = [
            f"[{i['category']}] {i['ref']} {i['title']} · "
            + (f"dup of {i['of']}" if i.get("of") else f"{i['days']}d")
            for i in data["items"][:10]
        ]
        if not lines:
            return "Backlog is clean ✨"
        header = (
            f"🧹 Backlog hygiene — {s['stale']} stale · "
            f"{s['unestimated']} unestimated · {s['unassigned']} unassigned"
            + (f" · {s['duplicates']} duplicate" if s["duplicates"] else "")
            + (f" · {s['unrefined']} unrefined" if s["unrefined"] else "")
            + (f" · {s['autopilot_skipped']} autopilot-skipped" if s["autopilot_skipped"] else "")
        )
        return ("\n".join([header] + lines))[:4000]
    if command == "/team":
        rows = await _fetch_team_load(session)
        return (
            "No active sprint — /team shows load for the current sprint."
            if rows is None
            else _render_team(rows)
        )
    if command == "/flow":
        data = (
            await DashboardService(session).flow_metrics(days=_FLOW_WINDOW_DAYS)
        ).model_dump(mode="json")
        return _render_flow(data)
    if command == "/usage":
        return _render_usage(await _fetch_llm_usage(session))
    if command == "/decisions":
        return _render_decisions(
            await decision_items(session),
            settings.app_public_url,
            datetime.now(timezone.utc),
        )
    if command == "/report":
        return render_sprint_report(await sprint_report_rows(session))
    return f"Unknown command {command}. Send /help to see what I understand."
