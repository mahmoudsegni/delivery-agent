"""Sprint service for business logic."""

import json
import logging
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import settings, team_today
from app.models.confidence import ConfidenceSnapshot
from app.models.proposal import Proposal
from app.models.sprint import Sprint
from app.models.standup import StandupRound
from app.models.task import Task
from app.schemas.sprint import (
    SprintBurndown,
    SprintCreate,
    SprintUpdate,
    SprintWithStats,
)
from app.services.agent_analysis_service import CONTAINER_TYPES
from app.services.groq_client import groq_chat

logger = logging.getLogger(__name__)


class SprintNotFoundError(Exception):
    """Raised when sprint is not found."""

    pass


class PendingReleaseNotesError(Exception):
    """Raised when a release-notes draft for this sprint awaits review."""

    pass


class PendingRetroError(Exception):
    """Raised when a retro digest for this sprint awaits review."""

    pass


class PendingScopeCutError(Exception):
    """Raised when a scope-cut proposal for this sprint awaits review."""

    pass


class SprintService:
    """Service for sprint business logic."""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def list_sprints(
        self,
        skip: int = 0,
        limit: int = 50,
        status: str | None = None,
    ) -> tuple[list[Sprint], int]:
        """
        List sprints with optional filtering.

        Args:
            skip: Number of records to skip
            limit: Maximum records to return
            status: Filter by sprint status

        Returns:
            Tuple of (sprints, total_count)
        """
        query = select(Sprint)

        if status:
            query = query.where(Sprint.status == status)

        # Get total count
        count_query = select(func.count()).select_from(query.subquery())
        total = await self.db.scalar(count_query) or 0

        # Get paginated results
        query = query.order_by(Sprint.start_date.desc()).offset(skip).limit(limit)
        result = await self.db.execute(query)
        sprints = list(result.scalars().all())

        return sprints, total

    async def get_sprint(self, sprint_id: UUID) -> Sprint:
        """
        Get sprint by ID.

        Raises:
            SprintNotFoundError: If sprint not found
        """
        result = await self.db.execute(
            select(Sprint).where(Sprint.id == str(sprint_id))
        )
        sprint = result.scalar_one_or_none()

        if sprint is None:
            raise SprintNotFoundError(f"Sprint not found: {sprint_id}")

        return sprint

    async def get_sprint_with_stats(self, sprint_id: UUID) -> SprintWithStats:
        """Get sprint with computed statistics."""
        sprint = await self.get_sprint(sprint_id)

        # Get task statistics
        result = await self.db.execute(
            select(
                func.count(Task.id).label("total"),
                func.count(Task.id).filter(Task.status == "done").label("completed"),
                func.coalesce(func.sum(Task.story_points), 0).label("total_points"),
                func.coalesce(
                    func.sum(Task.story_points).filter(Task.status == "done"), 0
                ).label("completed_points"),
            ).where(Task.sprint_id == str(sprint_id))
        )
        stats = result.one()

        total_tasks = stats.total or 0
        completed_tasks = stats.completed or 0
        total_points = stats.total_points or 0
        completed_points = stats.completed_points or 0

        progress = (completed_tasks / total_tasks * 100) if total_tasks > 0 else 0.0

        return SprintWithStats(
            id=sprint.id,
            name=sprint.name,
            goal=sprint.goal,
            start_date=sprint.start_date,
            end_date=sprint.end_date,
            status=sprint.status,
            capacity_hours=sprint.capacity_hours,
            capacity_breakdown=sprint.capacity_breakdown,
            velocity=sprint.velocity,
            retrospective_notes=sprint.retrospective_notes,
            release_notes=sprint.release_notes,
            created_at=sprint.created_at,
            updated_at=sprint.updated_at,
            total_tasks=total_tasks,
            completed_tasks=completed_tasks,
            total_story_points=total_points,
            completed_story_points=completed_points,
            progress_percentage=round(progress, 1),
        )

    async def create_sprint(self, data: SprintCreate) -> Sprint:
        """Create a new sprint. Without an explicit end date, sprints are two
        weeks (start + 13 days, so the window spans exactly 14 calendar days)."""
        sprint = Sprint(
            name=data.name,
            goal=data.goal,
            start_date=data.start_date,
            end_date=data.end_date or data.start_date + timedelta(days=13),
            capacity_hours=data.capacity_hours,
            capacity_breakdown=data.capacity_breakdown,
        )
        self.db.add(sprint)
        await self.db.flush()
        await self.db.refresh(sprint)
        return sprint

    async def update_sprint(self, sprint_id: UUID, data: SprintUpdate) -> Sprint:
        """Update an existing sprint."""
        sprint = await self.get_sprint(sprint_id)

        update_data = data.model_dump(exclude_unset=True)
        for field, value in update_data.items():
            setattr(sprint, field, value)
        # The rule the create route applies, judged on the stored dates when only
        # one of the two was sent — and a null date, which the NOT NULL columns
        # would otherwise turn into a 500 at flush.
        if sprint.end_date is None:
            raise ValueError("End date is required")
        if sprint.start_date is None:
            raise ValueError("Start date is required")
        if sprint.end_date < sprint.start_date:
            raise ValueError("End date must be after start date")

        await self.db.flush()
        await self.db.refresh(sprint)
        return sprint

    async def delete_sprint(self, sprint_id: UUID) -> None:
        """Delete a sprint (its snapshots and task links go first)."""
        sprint = await self.get_sprint(sprint_id)

        # confidence_snapshots.sprint_id is an FK with no cascade — the seeded
        # sprints each carry one, so skipping this is a 500 on the real DB.
        await self.db.execute(
            delete(ConfidenceSnapshot).where(
                ConfidenceSnapshot.sprint_id == str(sprint_id)
            )
        )

        # Unassign all tasks from this sprint
        await self.db.execute(
            Task.__table__.update()
            .where(Task.sprint_id == str(sprint_id))
            .values(sprint_id=None)
        )

        await self.db.delete(sprint)
        await self.db.flush()

    async def add_tasks_to_sprint(
        self, sprint_id: UUID, task_ids: list[UUID]
    ) -> list[Task]:
        """Add tasks to a sprint."""
        await self.get_sprint(sprint_id)  # Verify sprint exists

        result = await self.db.execute(
            select(Task).where(Task.id.in_([str(tid) for tid in task_ids]))
        )
        tasks = list(result.scalars().all())

        for task in tasks:
            task.sprint_id = str(sprint_id)

        await self.db.flush()
        return tasks

    async def remove_tasks_from_sprint(
        self, sprint_id: UUID, task_ids: list[UUID]
    ) -> list[Task]:
        """Remove tasks from a sprint (move back to backlog)."""
        await self.get_sprint(sprint_id)  # Verify sprint exists

        result = await self.db.execute(
            select(Task).where(
                Task.id.in_([str(tid) for tid in task_ids]),
                Task.sprint_id == str(sprint_id),
            )
        )
        tasks = list(result.scalars().all())

        for task in tasks:
            task.sprint_id = None

        await self.db.flush()
        return tasks

    async def get_sprint_tasks(
        self, sprint_id: UUID, status: str | None = None
    ) -> list[Task]:
        """Get all tasks in a sprint."""
        await self.get_sprint(sprint_id)  # Verify sprint exists

        query = (
            select(Task)
            .where(Task.sprint_id == str(sprint_id))
            .options(selectinload(Task.assignee))
        )

        if status:
            query = query.where(Task.status == status)

        query = query.order_by(Task.priority_order)

        result = await self.db.execute(query)
        return list(result.scalars().all())

    async def get_today_burndown_point(self, sprint_id: UUID) -> tuple[float, float]:
        """Return ``(ideal_remaining, actual_remaining)`` for TODAY, live.

        Computed entirely from current task state — it reads no snapshot. That
        matters: ``ConfidenceService`` calls this to derive ``velocity_vs_plan``,
        and if it were fed replayed snapshot history instead, confidence would
        become a function of yesterday's confidence and drift with no error and
        no failing test.

        The historical series lives in ``BurndownService.get_series``.
        """
        sprint = await self.get_sprint(sprint_id)

        total, done, _ = await self.work_units(sprint_id)
        total_points = float(total)
        actual_remaining = total_points - float(done)

        ideal_remaining = self.ideal_remaining_on(
            team_today(), sprint.start_date, sprint.end_date, total_points
        )
        return ideal_remaining, actual_remaining

    async def work_units(self, sprint_id: UUID | str) -> tuple[int, int, str]:
        """``(total, done, unit)`` of work in a sprint.

        Story points when the team estimates in points; otherwise item counts.
        Many Scrum teams (the on-prem ADO instance among them) never fill
        points, and a points-only burndown is then a flat line at zero.
        """
        result = await self.db.execute(
            select(
                func.coalesce(func.sum(Task.story_points), 0).label("pts"),
                func.coalesce(
                    func.sum(Task.story_points).filter(Task.status == "done"), 0
                ).label("pts_done"),
                func.count(Task.id).label("items"),
                func.count(Task.id).filter(Task.status == "done").label("items_done"),
            ).where(Task.sprint_id == str(sprint_id))
        )
        row = result.one()
        if int(row.pts or 0) > 0:
            return int(row.pts), int(row.pts_done or 0), "pts"
        return int(row.items or 0), int(row.items_done or 0), "items"

    @staticmethod
    def ideal_remaining_on(
        on: date, start: date, end: date, total_points: float
    ) -> float:
        """Straight-line plan value for a date, clamped to the sprint window.

        Deterministic, so the ideal line stays straight even across days that
        have no actual reading.
        """
        span = (end - start).days
        if span <= 0:
            return 0.0 if on >= end else total_points
        elapsed = min(max((on - start).days, 0), span)
        return round(total_points - (total_points / span) * elapsed, 1)

    async def get_burndown(self, sprint_id: UUID) -> SprintBurndown:
        """Burndown series for a sprint.

        Delegates to ``BurndownService``, which replays the daily confidence
        snapshots for history and appends today's live point.
        """
        from app.services.burndown_service import BurndownService

        return await BurndownService(self.db).get_series(sprint_id)

    async def activate_sprint(self, sprint_id: UUID) -> Sprint:
        """Activate a sprint (change status to active)."""
        sprint = await self.get_sprint(sprint_id)

        if sprint.status != "planning":
            raise ValueError(f"Can only activate sprints in 'planning' status, got: {sprint.status}")

        sprint.status = "active"
        await self.db.flush()
        await self.db.refresh(sprint)
        return sprint

    async def complete_sprint(self, sprint_id: UUID) -> Sprint:
        """Complete a sprint and calculate velocity."""
        sprint = await self.get_sprint(sprint_id)

        if sprint.status != "active":
            raise ValueError(f"Can only complete sprints in 'active' status, got: {sprint.status}")

        # Calculate velocity (story points completed)
        result = await self.db.execute(
            select(func.coalesce(func.sum(Task.story_points), 0)).where(
                Task.sprint_id == str(sprint_id),
                Task.status == "done",
            )
        )
        velocity = result.scalar() or 0

        sprint.status = "completed"
        sprint.velocity = velocity
        await self.db.flush()
        await self.db.refresh(sprint)
        return sprint

    async def cancel_sprint(self, sprint_id: UUID) -> Sprint:
        """Cancel a sprint that never completed: planning or active only.

        No velocity, no retro — a cancelled sprint is a dead one, and
        ``nextLifecycleAction`` leaves it alone. Open items stay in the sprint
        as they do on completion.
        """
        sprint = await self.get_sprint(sprint_id)

        if sprint.status not in ("planning", "active"):
            raise ValueError(
                f"Can only cancel sprints in 'planning' or 'active' status, got: {sprint.status}"
            )

        sprint.status = "cancelled"
        await self.db.flush()
        await self.db.refresh(sprint)
        return sprint

    async def get_active_sprint(self) -> Sprint | None:
        """The active sprint: the most recently started one when streams run in parallel.

        Per-stream work resolves through stream rollups or an explicit
        sprint_id, never through here.
        """
        result = await self.db.execute(
            select(Sprint)
            .where(Sprint.status == "active")
            .order_by(Sprint.start_date.desc(), Sprint.end_date.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def draft_release_notes(self, sprint_id: UUID) -> Proposal:
        """Draft markdown release notes from a sprint's done work.

        The facts (done tasks) come from the DB; the LLM only words them into
        a grouped changelog. Returns a ``release_notes`` proposal in
        ``pending_review`` — nothing is pushed anywhere until a human approves.
        """
        sprint = await self.get_sprint(sprint_id)

        if await self._draft_for("release_notes", sprint_id):
            raise PendingReleaseNotesError(
                f"A release-notes draft for {sprint.name} is already pending review."
            )

        done = await self.get_sprint_tasks(sprint_id, status="done")
        facts = [
            {
                "item": f"#{t.external_id}" if t.external_id else f"#{t.id[:8]}",
                "title": t.title,
                "type": t.work_item_type,
                "area": t.project_name,
            }
            for t in done
        ]
        markdown = await groq_chat(
            [
                {
                    "role": "system",
                    "content": "You are a technical writer drafting release notes. "
                    "Return markdown only.",
                },
                {
                    "role": "user",
                    "content": (
                        f"Draft release notes for {sprint.name} (ended {sprint.end_date}). "
                        f"Done items (facts — use only these, one bullet each, grouped under "
                        f"Features / Bug fixes / Other, every bullet references its item id):\n"
                        f"{json.dumps(facts, ensure_ascii=False)}\n"
                        "Start with a one-line summary and a `## <sprint name>` heading."
                    ),
                },
            ]
        )

        proposal = Proposal(
            type="release_notes",
            state="pending_review",
            content={"sprint_id": str(sprint_id), "markdown": markdown},
            reasoning=f"Release notes draft for {sprint.name} from {len(done)} done item(s).",
            confidence="medium",
            created_by_agent="release-notes",
        )
        self.db.add(proposal)
        await self.db.flush()
        await self.db.refresh(proposal)
        return proposal

    async def _draft_for(
        self, proposal_type: str, sprint_id: UUID, state: str | None = "pending_review"
    ) -> Proposal | None:
        """The proposal of ``proposal_type`` for this sprint in ``state`` (any state when
        None), if any. Proposals carry the sprint inside JSON, so the match is in python."""
        query = select(Proposal).where(Proposal.type == proposal_type)
        if state:
            query = query.where(Proposal.state == state)
        found = (await self.db.execute(query)).scalars()
        return next(
            (p for p in found if (p.content or {}).get("sprint_id") == str(sprint_id)),
            None,
        )

    async def has_scope_cut(self, sprint_id: UUID) -> bool:
        """Any scope_cut proposal for this sprint, whatever its state — the beat check's
        once-per-sprint marker (a rejected cut must not come back every 30 min)."""
        return await self._draft_for("scope_cut", sprint_id, state=None) is not None

    async def draft_retro(self, sprint_id: UUID) -> Proposal:
        """Draft a markdown sprint retro (shipped / carried over / blockers / changes).

        Facts come from the DB (tasks, work units, analyzed standups inside the
        sprint window); the LLM only words them. Returns a ``retro_digest``
        proposal in ``pending_review`` — nothing is sent until a human approves.
        """
        sprint = await self.get_sprint(sprint_id)
        if sprint.status != "completed":
            raise ValueError(f"Retro needs a completed sprint; {sprint.name} is {sprint.status}.")

        if await self._draft_for("retro_digest", sprint_id):
            raise PendingRetroError(f"A retro digest for {sprint.name} is already pending review.")

        tasks = await self.get_sprint_tasks(sprint_id)

        def item(t):
            return {"item": f"#{t.external_id}" if t.external_id else f"#{t.id[:8]}", "title": t.title}

        shipped = [item(t) for t in tasks if t.status == "done"]
        carried = [item(t) for t in tasks if t.status != "done"]
        committed, done, unit = await self.work_units(sprint_id)

        window_lo = datetime.combine(sprint.start_date, time.min, tzinfo=timezone.utc)
        window_hi = datetime.combine(sprint.end_date, time.max, tzinfo=timezone.utc)
        rounds = await self.db.execute(
            select(StandupRound).where(
                StandupRound.status == "analyzed",
                StandupRound.created_at.between(window_lo, window_hi),
            )
        )
        standups = [((r.summary or {}).get("summary") or "")[:500] for r in rounds.scalars()]

        markdown = await groq_chat(
            [
                {
                    "role": "system",
                    "content": "You are an agile coach drafting a sprint retrospective. "
                    "Return markdown only.",
                },
                {
                    "role": "user",
                    "content": (
                        f"Draft a sprint retro for {sprint.name} "
                        f"({sprint.start_date} to {sprint.end_date}). {done} of {committed} "
                        f"{unit} done.\n"
                        f"Shipped items (facts, every bullet must reference its item id):\n"
                        f"{json.dumps(shipped, ensure_ascii=False)}\n"
                        f"Carried-over items (facts, every bullet must reference its item id):\n"
                        f"{json.dumps(carried, ensure_ascii=False)}\n"
                        f"Standup summaries from the sprint (facts; list blockers that recur "
                        f"across them, or say none reported):\n"
                        f"{json.dumps(standups, ensure_ascii=False)}\n"
                        "Sections, in order: ## Shipped / ## Carried over / ## Recurring blockers / "
                        "## Suggested changes (2-3 concrete process changes grounded in the "
                        "standup summaries). Invent nothing."
                    ),
                },
            ],
            feature="retro_digest",
        )

        proposal = Proposal(
            type="retro_digest",
            state="pending_review",
            content={"sprint_id": str(sprint_id), "markdown": markdown},
            reasoning=(
                f"Retro digest for {sprint.name}: {len(shipped)} shipped, "
                f"{len(carried)} carried over, {len(standups)} standup(s)."
            ),
            confidence="medium",
            created_by_agent="retro",
        )
        self.db.add(proposal)
        await self.db.flush()
        await self.db.refresh(proposal)
        return proposal

    async def draft_scope_cut(self, sprint_id: UUID) -> Proposal:
        """Draft a scope-cut proposal from the active sprint's mid-sprint additions.

        Deterministic, no LLM: the items that arrived after the sprint started
        *are* the proposal (#92); the ones not started yet are proposed to
        defer, started work is kept. Returns a ``scope_cut`` proposal in
        ``pending_review`` — ADO stays read-only, the human decides.
        """
        from app.services.dashboard_service import DashboardService  # module-level: circular

        sprint = await self.get_sprint(sprint_id)
        if sprint.status != "active":
            raise ValueError("Scope cuts apply to the active sprint")
        if await self._draft_for("scope_cut", sprint_id):
            raise PendingScopeCutError(
                f"A scope-cut proposal for {sprint.name} is already pending review."
            )

        investment = await DashboardService(self.db).investment_profile(str(sprint_id))
        share = investment.unplanned_share or 0
        if investment.unplanned_items == 0 or share < settings.scope_creep_threshold:
            raise ValueError(
                f"Unplanned share {share:g}% is below the {settings.scope_creep_threshold}% threshold"
            )

        # Same predicate as the investment tile's unplanned count. Containers
        # (Epic/Feature/Release) are not sprint work — filtered here, in python,
        # so a NULL work_item_type (local task) still counts, as it does there.
        rows = (
            await self.db.execute(
                select(Task)
                .where(
                    Task.sprint_id == sprint.id,
                    func.date(func.coalesce(Task.external_created_at, Task.created_at))
                    > sprint.start_date,
                )
                .order_by(Task.created_at.desc())
            )
        ).scalars().all()
        items = [
            {
                "item": f"#{t.external_id}" if t.external_id else f"#{t.id[:8]}",
                "title": t.title,
                "status": t.status,
                "points": t.story_points or 0,
                "added": str((t.external_created_at or t.created_at).date()),
            }
            for t in rows
            if t.work_item_type not in CONTAINER_TYPES
        ]
        not_started = ("backlog", "todo")
        defer = [i["item"] for i in items if i["status"] in not_started]
        bullets = "\n".join(
            f"- **{i['item']}** {i['title']} — {i['points']} pts, {i['status']} "
            + ("→ defer" if i["status"] in not_started else "— keep")
            for i in items
        )
        markdown = (
            f"## Scope creep in {sprint.name}\n\n"
            f"{share:g}% of the sprint's points arrived after it started ({len(items)} items).\n\n"
            f"{bullets}\n"
        )

        proposal = Proposal(
            type="scope_cut",
            state="pending_review",
            content={
                "sprint_id": str(sprint_id),
                "unplanned_share": share,
                "unplanned_points": investment.unplanned_points,
                "total_points": investment.total_points,
                "items": items,
                "defer": defer,
                "markdown": markdown,
            },
            reasoning=(
                f"{len(items)} items ({share:g}%) added after {sprint.name} started — "
                f"{len(defer)} not started, proposed to defer."
            ),
            confidence="high",
            created_by_agent="scope-watch",
        )
        self.db.add(proposal)
        await self.db.flush()
        await self.db.refresh(proposal)
        return proposal

    async def draft_recovery_cut(self, sprint_id: UUID, forecast: dict[str, Any]) -> Proposal:
        """Draft a scope-cut proposal sized to the forecast: the sprint is at risk, so
        the not-started items are listed lowest priority first until the median lands
        inside the window. Deterministic, no LLM — the forecast's numbers are the
        proposal. Returns a ``scope_cut`` proposal in ``pending_review``; the human
        decides, and one automatic cut a sprint (``has_scope_cut`` is the marker).
        """
        sprint = await self.get_sprint(sprint_id)
        if sprint.status != "active":
            raise ValueError("Recovery cuts apply to the active sprint")
        if await self._draft_for("scope_cut", sprint_id):
            raise PendingScopeCutError(
                f"A scope-cut proposal for {sprint.name} is already pending review."
            )

        remaining, p50 = int(forecast["remaining"]), int(forecast["p50_days"])
        unit = forecast["unit"]
        days_left = (sprint.end_date - team_today()).days
        # ponytail: cuts to the median — an 85% recovery wants a second dial
        over = round(remaining - remaining * days_left / p50, 1)
        if over <= 0:
            raise ValueError(f"the {p50}d median fits the {days_left}d left — nothing to cut")

        rows = await self.db.execute(
            select(Task).where(Task.sprint_id == sprint.id).order_by(Task.created_at.desc())
        )
        rank = {"low": 0, "medium": 1, "high": 2, "critical": 3}
        candidates = sorted(
            (
                t
                for t in rows.scalars()
                if t.status in ("backlog", "todo") and t.work_item_type not in CONTAINER_TYPES
            ),
            key=lambda t: rank.get(t.priority, 1),  # stable: newest first within a priority
        )

        def size(t: Task) -> int:
            return (t.story_points or 0) if unit == "pts" else 1

        defer, cut = [], 0
        for t in candidates:
            if cut >= over:
                break
            defer.append(t)
            cut += size(t)
        if not defer:
            raise ValueError("no not-started item left to defer")

        items = [
            {
                "item": f"#{t.external_id}" if t.external_id else f"#{t.id[:8]}",
                "title": t.title,
                "status": t.status,
                "points": t.story_points or 0,
            }
            for t in candidates
        ]
        bullets = "\n".join(
            f"- **{i['item']}** {i['title']} — {i['points']} pts, {i['status']} "
            + ("→ defer" if k < len(defer) else "— keep")
            for k, i in enumerate(items)
        )
        markdown = (
            f"## Recovery plan for {sprint.name}\n\n"
            f"The forecast puts the median {p50}d out for {remaining} {unit} with {days_left}d "
            f"left — about {over:g} {unit} over. Defer the not-started items below, lowest "
            f"priority first, to bring the median inside the window ({cut} {unit}).\n\n"
            f"{bullets}\n"
        )
        proposal = Proposal(
            type="scope_cut",
            state="pending_review",
            content={
                "sprint_id": str(sprint_id),
                "unit": unit,
                "remaining": remaining,
                "p50_days": p50,
                "days_left": days_left,
                "over": over,
                "items": items,
                "defer": [i["item"] for i in items[: len(defer)]],
                "markdown": markdown,
            },
            reasoning=(
                f"Median {p50}d vs {days_left}d left — {len(defer)} not-started item(s) "
                f"({cut} {unit}) proposed to defer, lowest priority first."
            ),
            confidence="medium",
            created_by_agent="risk-watch",
        )
        self.db.add(proposal)
        await self.db.flush()
        await self.db.refresh(proposal)
        return proposal
