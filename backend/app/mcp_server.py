"""Read-only MCP server: delivery data for Claude/Cursor (issue #16).

Streamable HTTP only, mounted by app.main at /mcp. Every tool opens its own
short DB session through the same services the REST API uses — no new logic,
no writes. Vendors in this space (Linear, LinearB, Swarmia) all ship remote
MCP as the integration surface now; this is our thin version of it.
"""

import json
from datetime import datetime, timezone
from statistics import median
from uuid import UUID

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from sqlalchemy import select

from app.api.v1.exec import DecisionItem, _utc, decision_items
from app.database import async_session_maker
from app.models.proposal import Proposal
from app.schemas.sprint import SprintResponse
from app.schemas.task import TaskResponse
from app.services.agent_analysis_service import AgentAnalysisService
from app.services.brief_service import BriefService
from app.services.dashboard_service import DashboardService
from app.services.forecast_service import forecast as run_forecast
from app.services.sprint_report_service import render_sprint_report, sprint_report_rows
from app.services.sprint_service import SprintNotFoundError, SprintService
from app.services.task_service import TaskService

server = MCPServer(
    name="delivery-agent",
    instructions=(
        "Read-only access to this team's delivery data: the live snapshot "
        "the morning brief is written from, the backlog, sprints, Monte "
        "Carlo completion forecasts, backlog-grooming hygiene, flow "
        "metrics (cycle time, throughput, aging WIP), the weekly sprint "
        "report (the week's numbers on demand), review-queue aging "
        "(how long decisions sit, agent vs human), and the decision queue "
        "(which decisions are waiting on a human right now). Call "
        "delivery_snapshot first — it usually answers 'what's going on' "
        "in one shot."
    ),
)


@server.tool()
async def delivery_snapshot() -> str:
    """Everything the morning brief is written from, in one JSON blob:
    stream health, portfolio confidence + 7-day trend, active sprint,
    what shipped in the last day, AI-workforce stats, latest standup
    summary, pending proposal counts, and scope creep (share of the active
    sprint's points added after it started)."""
    async with async_session_maker() as db:
        return json.dumps(await BriefService(db).assemble_snapshot(), default=str)


@server.tool()
async def backlog(status: str | None = None, limit: int = 25) -> str:
    """List tasks, newest first. Optional status filter: backlog, todo,
    in_progress, review, done."""
    async with async_session_maker() as db:
        tasks, total = await TaskService(db).list_tasks(
            status_filter=status, limit=limit
        )
        return json.dumps(
            {
                "total": total,
                "tasks": [TaskResponse.model_validate(t).model_dump(mode="json") for t in tasks],
            }
        )


@server.tool()
async def forecast(sprint_id: str) -> str:
    """Monte Carlo completion odds for a sprint: p50/p85 days remaining,
    on-time probability, weekly throughput. Find sprint ids via sprints()."""
    try:
        sprint_uuid = UUID(sprint_id)
    except ValueError:
        return json.dumps({"error": "sprint_id must be a UUID"})
    async with async_session_maker() as db:
        try:
            return json.dumps(await run_forecast(db, sprint_uuid), default=str)
        except SprintNotFoundError:
            return json.dumps({"error": f"sprint {sprint_id} not found"})


@server.tool()
async def sprints() -> str:
    """List sprints with id, name, goal, dates and status."""
    async with async_session_maker() as db:
        rows, total = await SprintService(db).list_sprints()
        return json.dumps(
            {
                "total": total,
                "sprints": [SprintResponse.model_validate(s).model_dump(mode="json") for s in rows],
            }
        )


@server.tool()
async def grooming() -> str:
    """Backlog hygiene: stale / unestimated / unassigned items, duplicate titles (each copy names the item it duplicates) and unrefined items (no description) and autopilot-skipped items (the autopilot's triage passed on them; an edit to a triage field re-arms them), with counts; every row carries its task_id."""
    async with async_session_maker() as db:
        return json.dumps(await AgentAnalysisService(db).grooming_data(), default=str)


@server.tool()
async def flow(days: int = 30) -> str:
    """Flow metrics: cycle/lead time percentiles, daily throughput, aging WIP."""
    days = min(max(days, 1), 90)
    async with async_session_maker() as db:
        return json.dumps(
            (await DashboardService(db).flow_metrics(days=days)).model_dump(mode="json")
        )


# Decision-wait aging (#49/#66). Mirror of frontend/src/lib/proposalAging.ts —
# change one, change the other. Definitions: who = created_by_agent set →
# "agent", else "human"; a proposal is *decided* when state ∈ DECIDED and
# reviewed_at is set, its wait = reviewed_at − created_at in hours; median =
# statistics.median (even count → mean of the middle pair); ratio = agent
# median ÷ human median, only when both exist and the human median is nonzero;
# *pending* = state == pending_review, age = now − created_at; pending_over_24h
# counts age > 24h per who; oldest_hours = max age over ALL pending, not just
# the >24h ones. Computed over every proposal (no REST default limit of 50).
_DECIDED = frozenset({"approved", "rejected", "executed", "failed"})


def proposal_aging(rows, now: datetime | None = None) -> dict:
    """Pure stats over (created_by_agent, state, created_at, reviewed_at) rows."""
    now = now or datetime.now(timezone.utc)
    waits: dict[str, list[float]] = {"agent": [], "human": []}
    over_24h = {"agent": 0, "human": 0}
    oldest: float | None = None
    for created_by_agent, state, created_at, reviewed_at in rows:
        who = "agent" if created_by_agent else "human"
        if state in _DECIDED and reviewed_at:
            waits[who].append((reviewed_at - created_at).total_seconds() / 3600)
        if state == "pending_review":
            if created_at.tzinfo is None:  # naive driver; same tolerance as _days_since
                created_at = created_at.replace(tzinfo=timezone.utc)
            age = (now - created_at).total_seconds() / 3600
            if age > 24:
                over_24h[who] += 1
            oldest = age if oldest is None else max(oldest, age)
    med = {who: median(xs) if xs else None for who, xs in waits.items()}
    return {
        "agent": {"decided": len(waits["agent"]), "median_wait_hours": med["agent"]},
        "human": {"decided": len(waits["human"]), "median_wait_hours": med["human"]},
        "ratio": med["agent"] / med["human"] if med["agent"] is not None and med["human"] else None,
        "pending_over_24h": {**over_24h, "oldest_hours": oldest},
    }


@server.tool()
async def review_aging() -> str:
    """Decision-wait aging: how long proposals sit before someone decides, split
    agent-authored vs human-authored — decided counts, median wait hours,
    agent÷human ratio, pending >24h and oldest pending. Answers 'is my work
    aging in the human queue?'."""
    async with async_session_maker() as db:
        rows = await db.execute(
            select(Proposal.created_by_agent, Proposal.state, Proposal.created_at, Proposal.reviewed_at)
        )
        return json.dumps(proposal_aging(rows))


def _decision_row(d: DecisionItem, now: datetime) -> dict:
    """One queue row for a coding agent: what and how old, never the reasoning."""
    age = (
        None
        if d.created_at is None
        else max(0, int((now - _utc(d.created_at)).total_seconds() // 3600))
    )
    return {
        "id": d.id,
        "type": d.type,
        "state": d.state,
        "escalated": d.escalated,
        "summary": d.summary,
        "age_hours": age,
        "task_id": d.task_id,
        "task_title": d.task_title,
        "pr_url": d.pr_url,
        "run_status": d.run_status,
    }


@server.tool()
async def decisions(limit: int = 20) -> str:
    """Decisions waiting on a human, escalations first: id, type, summary, age
    — the Command Center queue. Read-only; the human decides on the Proposals
    page. Answers 'what is stuck on me?'."""
    async with async_session_maker() as db:
        items = await decision_items(db)
    now = datetime.now(timezone.utc)
    return json.dumps([_decision_row(d, now) for d in items[: min(max(limit, 1), 50)]])


@server.tool()
async def blockers() -> str:
    """What's stuck right now: heuristic detection over task state, standup
    answers and load — no LLM. Same facts as Telegram /blockers."""
    async with async_session_maker() as db:
        data = await AgentAnalysisService(db).detect_blockers_data()
    data["blockers"] = data["blockers"][:20]
    return json.dumps(data, default=str)


@server.tool()
async def capacity() -> str:
    """Per-member capacity vs assigned load for the active sprint (hours, open
    points, in progress, stale). Same rows as /team; sprint null when none is
    active."""
    async with async_session_maker() as db:
        sprint = await SprintService(db).get_active_sprint()
        if sprint is None:
            return json.dumps({"sprint": None, "members": []})
        rows = await DashboardService(db).team_load(sprint.id)
        return json.dumps(
            {
                "sprint": {"id": str(sprint.id), "name": sprint.name},
                "members": [r.model_dump(mode="json") for r in rows],
            }
        )


@server.tool()
async def sprint_report() -> str:
    """The weekly sprint report on demand — the same text the Friday push and
    /report send ("text") plus its numbers: done this week vs last, agent-merged
    share, review aging, blockers and the decision queue."""
    async with async_session_maker() as db:
        rows = await sprint_report_rows(db)
    return json.dumps({"text": render_sprint_report(rows), **rows}, default=str)


# ponytail: DNS-rebinding protection off — same posture as the REST API
# mounted around it (no host/origin checks there either); the passcode gate
# still covers /mcp on exposed deployments. Revisit if MCP goes public.
http_app = server.streamable_http_app(
    streamable_http_path="/mcp",
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)
