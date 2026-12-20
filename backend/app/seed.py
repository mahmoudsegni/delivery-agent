"""Seed the database with a clean, realistic demo dataset.

Wipes the working tables (FK-safe order) and inserts a curated set of team
members, tasks, streams, active sprints, a backfilled release-confidence trend,
and example proposals (including a cross-stream escalation) so the app boots
with coherent, persisted data instead of empty Phase 1 views.

Run inside the backend container:

    docker exec delivery-agent-backend python -m app.seed            # reset the demo
    docker exec delivery-agent-backend python -m app.seed --if-empty  # seed only when the DB is empty

(compose's one-shot `init` service runs migrations then `--if-empty` on boot.)
"""

import asyncio
import sys
from datetime import date, datetime, time, timedelta, timezone

from sqlalchemy import delete, func, select

from app.database import async_session_maker
from app.models.agent_run import AgentRun
from app.models.agent_run_event import AgentRunEvent
from app.models.confidence import ConfidenceSnapshot
from app.models.feature import Feature
from app.models.llm_call import LLMCall
from app.models.proposal import Proposal
from app.models.sprint import Sprint
from app.models.standup import StandupEntry, StandupRound
from app.models.stream import Stream
from app.models.task import Task
from app.models.team import TeamMember
from app.services.coding_run_service import pr_proposal_for

# (full name, short name used on tasks, team, role)
MEMBERS = [
    ("Sarah Chen", "Sarah", "Platform", "tech_lead"),
    ("Diego Alvarez", "Diego Alvarez", "Platform", "developer"),
    ("Priya Nair", "Priya Nair", "Platform", "developer"),
    ("Tomás Silva", "Tomás Silva", "Mobile", "developer"),
    ("Emma Fischer", "Emma Fischer", "Mobile", "developer"),
    ("Jonah Klein", "Jonah Klein", "Mobile", "developer"),
    ("Aisha Rahman", "Aisha Rahman", "Quality", "qa"),
]

# (external_id, title, status, assignee short name, story_points)
# Statuses are tuned so live confidence agrees with the backfilled trend:
# Storefront (4101-107, 112-114, 116-117, 120-121) burns down healthily
# (mostly done) while Loyalty & Infra lags (mostly todo + a blocker).
TASKS = [
    (4101, "Storefront Full test Cycle 6", "done", "Sarah", 26),
    (4103, "O1 - As a system, I want to create a section in the storefront catalog", "done", "Diego Alvarez", 8),
    (4104, "O2 - As a Storefront user, I want to be able to share a cart with another Storefront user", "done", "Priya Nair", 12),
    (4105, "O3 - As a Storefront user, I want to receive order status updates", "done", "Tomás Silva", 6),
    (4106, "O4 - As a Storefront user, I want to know the status of the orders I placed", "done", "Emma Fischer", 4),
    (4107, "O5 - As a Storefront user, I want to know the status of my delivery", "in_progress", "Jonah Klein", 8),
    (4108, "Refactor and Create automation test cases Phase 10", "todo", "Aisha Rahman", 20),
    (4109, "TP001 - [Loyalty] Update DAL for all get services", "in_progress", "Sarah", 16),
    (4110, "TP002 - [Pulse] Documentation for CDN suggested solution", "todo", "Diego Alvarez", 4),
    (4111, "TP003 - [Pulse] POC for CDN suggested solution", "todo", "Priya Nair", 15),
    (4112, "O1.1 - As a Storefront User, I want to send a group order invite to another Storefront user", "done", "Tomás Silva", 8),
    (4113, "O1.3 - As a Storefront iOS user, I want to be able to select saved addresses", "done", "Emma Fischer", 6),
    (4114, "O1.2 - As a Storefront user, I want to invite another user from my device contacts", "review", "Jonah Klein", 10),
    (4115, "Move EF migration to be a separated project", "in_progress", "Aisha Rahman", 12),
    (4116, "Support sending silent order notifications", "in_progress", "Sarah", 4),
    (4117, "Add flag to notifications to show order hold status", "done", "Diego Alvarez", 4),
    (4118, "Update the projects to use Redis Sentinel", "todo", "Priya Nair", 8),
    (4119, "Send logs to Elastic", "todo", "Tomás Silva", 12),
    (4120, "Use dynamic templates to trigger order actions", "in_progress", "Emma Fischer", 20),
    (4121, "Order number generator on DB", "todo", "Jonah Klein", 14),
    (4122, "Review and prepare to merge V0 to development", "done", "Aisha Rahman", 8),
    (4123, "Optimize Loyalty Points Initial Load with Progressive Fetching", "done", "Sarah", 16),
    (4124, "Security audit for release 2.0", "review", "Aisha Rahman", 24),
]

# One line per task, so /groom's "unrefined" (no description) shows a mixed backlog in the
# demo. Deliberately missing: 4108, 4110, 4121 — three open items, so /groom lists exactly three unrefined.
DESCRIPTIONS = {
    4101: "Regression pass over the whole storefront before the Cycle 6 release: cart, checkout, order status, notifications.",
    4103: "Catalog admins add a section (name, position, visibility) without a deploy; it appears in the storefront navigation.",
    4104: "A cart owner invites a second user by email; both see live cart updates and either can check out.",
    4105: "Email + push on every status change (confirmed, shipped, delivered), each with the deep link to the order.",
    4106: "Order history page: per-order status, ETA and the carrier's tracking link.",
    4107: "Live delivery map on the order page — driver position refreshed every 30s, ETA included.",
    4109: "Loyalty data-access layer: every Get* service moves to the new points schema with read replicas.",
    4111: "Spike: serve the storefront's top 20 routes through the CDN and measure TTFB from three regions.",
    4112: "Group orders: the initiator sends an invite link; invitees add items before the initiator pays.",
    4113: "Saved addresses in the iOS app — list, default flag, and a picker at checkout.",
    4114: "Contact picker (iOS + Android) for group-order invites, with the permission-denied path handled.",
    4115: "Entity Framework migrations leave the main assembly: a dedicated migrations project the DBA runs.",
    4116: "Silent push for order updates so the app refreshes the order list without waking the user.",
    4117: "A per-channel flag that keeps hold-status notifications from customers until finance releases them.",
    4118: "Swap the single Redis endpoint for Sentinel (three nodes) in every environment; connection string in Key Vault.",
    4119: "Ship application and access logs to the Elastic cluster: index templates, retention, and the dashboards on-call reads.",
    4120: "Order-action emails (confirm, ship, deliver) move to dynamic templates so marketing edits the copy.",
    4122: "Code review of the V0 branch, conflict resolution and the merge plan into development.",
    4123: "The points wallet loads its first page in under 300ms and fetches the rest in the background.",
    4124: "External pen test + dependency scan before 2.0; findings tracked with severity and owner.",
}

# Which tasks belong to which stream's active sprint (by external_id).
MESSAGING_IDS = {
    4101, 4103, 4104, 4105, 4106, 4107,
    4112, 4113, 4114, 4116, 4117, 4120, 4121,
}
CALENDAR_IDS = {
    4108, 4109, 4110, 4111, 4115,
    4118, 4119, 4122, 4123, 4124,
}
# In-progress tasks backdated past the 3-day threshold so the blocker heuristic
# flags them (drags the Loyalty & Infra stream's confidence down).
BLOCKER_IDS = {4109}
# Sprint items the sprint absorbed mid-flight: created N days ago, i.e. after
# planning (unplanned-work share on the Investment tile). Every other sprint
# task is backdated to before its sprint started.
UNPLANNED_IDS = {4116: 2, 4117: 1, 4120: 3, 4115: 2, 4118: 3, 4119: 1}  # days ago

# The pr_open CDN run's diff (task 4111): the provider table, the origin-shield
# lookup and its test — the shape the mock agent hands back. The test file is
# what makes "tests added/updated" an honest ✓ on the card.
_CDN_DIFF = """\
diff --git a/platform_lib/cdn/config.py b/platform_lib/cdn/config.py
new file mode 100644
--- /dev/null
+++ b/platform_lib/cdn/config.py
@@ -0,0 +1,7 @@
+CDN_PROVIDERS = ("akamai", "cloudfront", "fastly")
+
+ORIGIN_SHIELD = {"emea": "frankfurt", "apac": "singapore", "default": "ashburn"}
+
+
+def origin_shield(region: str) -> str:
+    return ORIGIN_SHIELD.get(region.lower(), ORIGIN_SHIELD["default"])
diff --git a/platform_lib/cdn/test_config.py b/platform_lib/cdn/test_config.py
new file mode 100644
--- /dev/null
+++ b/platform_lib/cdn/test_config.py
@@ -0,0 +1,4 @@
+from platform_lib.cdn.config import origin_shield
+
+def test_origin_shield():
+    assert origin_shield("EMEA") == "frankfurt" and origin_shield("us") == "ashburn"
"""

# Features group tasks within a stream (the "what"). feature name -> external_ids.
MESSAGING_FEATURES = {
    "Core Storefront": {4101, 4103, 4104, 4105, 4106, 4107, 4112, 4113, 4114},
    "Notifications": {4116, 4117, 4120, 4121},
}
CALENDAR_FEATURES = {
    "Loyalty Services": {4108, 4109, 4122, 4123},
    "Infra & Release 2.0": {4110, 4111, 4115, 4118, 4119, 4124},
}


def _email(short: str) -> str:
    slug = short.lower().replace(" ", "").replace(".", "")
    return f"{slug}@delivery.local"


def _backfill_snapshots(
    sprint_id: str, start_value: float, end_value: float, ahead_on_last: bool
) -> list[ConfidenceSnapshot]:
    """Build 14 daily snapshots ramping linearly start_value -> end_value.

    Inserted directly (not via the live service) so the demo trend shape is
    deterministic and the sparkline / direction slope are non-trivial.
    """
    today = date.today()
    span = 14
    snaps: list[ConfidenceSnapshot] = []
    for i in range(span):
        day = today - timedelta(days=span - 1 - i)  # today-13 .. today
        value = round(start_value + (end_value - start_value) * i / (span - 1), 1)
        is_last = i == span - 1
        snaps.append(
            ConfidenceSnapshot(
                sprint_id=sprint_id,
                snapshot_date=day,
                confidence_value=value,
                # Keep the four factors == value so the card's bars read coherently.
                scope_remaining=value,
                velocity_vs_plan=value,
                open_blockers=value,
                untested_surface=value,
                factors={"schedule_ahead": bool(ahead_on_last and is_last)},
            )
        )
    return snaps


async def seed(if_empty: bool = False) -> None:
    async with async_session_maker() as session:
        if if_empty and await session.scalar(select(func.count()).select_from(TeamMember)):
            print("DB not empty — skipping seed (run without --if-empty to re-seed)")
            return

        # Wipe in FK-safe order (children before parents).
        await session.execute(delete(StandupEntry))
        await session.execute(delete(StandupRound))
        await session.execute(delete(ConfidenceSnapshot))
        await session.execute(delete(AgentRunEvent))  # references agent_runs
        await session.execute(delete(LLMCall))
        await session.execute(delete(AgentRun))  # references tasks + proposals
        await session.execute(delete(Task))
        await session.execute(delete(Feature))  # referenced by tasks
        await session.execute(delete(Proposal))
        await session.execute(delete(Sprint))
        await session.execute(delete(Stream))
        await session.execute(delete(TeamMember))
        await session.flush()

        # Members, keyed by short name so tasks can resolve assignee_id.
        short_to_id: dict[str, str] = {}
        for full_name, short, _team, role in MEMBERS:
            member = TeamMember(
                name=full_name,
                email=_email(short),
                role=role,
                capacity_hours_per_sprint=40,
                is_available=True,
            )
            session.add(member)
            await session.flush()  # populate member.id
            short_to_id[short] = member.id

        # Streams (status/direction are derived, never stored here).
        messaging = Stream(
            name="Storefront",
            description="Customer storefront: cart, checkout, order status, notifications.",
            owner_id=short_to_id["Sarah"],
        )
        calendar = Stream(
            name="Loyalty & Infra",
            description="Loyalty services, CDN, infra hardening, release 2.0 audit.",
            owner_id=short_to_id["Aisha Rahman"],
        )
        session.add_all([messaging, calendar])
        await session.flush()  # populate stream ids

        # Features per stream (the "what"); build external_id -> feature_id.
        ext_to_feature_id: dict[int, str] = {}
        for stream, feature_groups in (
            (messaging, MESSAGING_FEATURES),
            (calendar, CALENDAR_FEATURES),
        ):
            for name, ext_ids in feature_groups.items():
                feature = Feature(name=name, stream_id=stream.id)
                session.add(feature)
                await session.flush()  # populate feature.id
                for ext_id in ext_ids:
                    ext_to_feature_id[ext_id] = feature.id

        # One active sprint per stream, straddling today (so burndown has a
        # 'today' point and the daily job has live work to snapshot).
        today = date.today()
        messaging_sprint = Sprint(
            name="Storefront Sprint 2403",
            goal="Ship the core storefront path (O1-O5) to review.",
            start_date=today - timedelta(days=7),
            end_date=today + timedelta(days=7),
            status="active",
            capacity_hours=240,
            stream_id=messaging.id,
        )
        calendar_sprint = Sprint(
            name="Loyalty Sprint 2403",
            goal="Land loyalty DAL + infra prerequisites for release 2.0.",
            start_date=today - timedelta(days=7),
            end_date=today + timedelta(days=7),
            status="active",
            capacity_hours=200,
            stream_id=calendar.id,
        )
        session.add_all([messaging_sprint, calendar_sprint])
        await session.flush()  # populate sprint ids

        # Tasks, assigned to the matching stream's sprint.
        blocker_backdate = datetime.now(timezone.utc) - timedelta(days=5)
        task_by_ext: dict[int, Task] = {}
        for external_id, title, status_, assignee_short, points in TASKS:
            sprint = None
            if external_id in MESSAGING_IDS:
                sprint = messaging_sprint
            elif external_id in CALENDAR_IDS:
                sprint = calendar_sprint
            sprint_id = sprint.id if sprint else None
            task = Task(
                title=title,
                status=status_,
                priority="medium",
                assignee_id=short_to_id.get(assignee_short),
                story_points=points,
                external_id=str(external_id),
                source="local",
                sprint_id=sprint_id,
                feature_id=ext_to_feature_id.get(external_id),
                description=DESCRIPTIONS.get(external_id),
            )
            # Backdate selected in-progress tasks so they count as blockers.
            if external_id in BLOCKER_IDS:
                task.updated_at = blocker_backdate
            # Planned three days before the sprint unless the sprint absorbed
            # the item mid-flight.
            if sprint is not None:
                task.created_at = (
                    datetime.now(timezone.utc) - timedelta(days=UNPLANNED_IDS[external_id])
                    if external_id in UNPLANNED_IDS
                    else datetime.combine(
                        sprint.start_date - timedelta(days=3), time(9, 0), tzinfo=timezone.utc
                    )
                )
            session.add(task)
            task_by_ext[external_id] = task

        # Backfilled daily confidence trend: Storefront improving -> Ahead,
        # Loyalty declining -> Behind (but healthy; portfolio avg stays green).
        snapshots = (
            _backfill_snapshots(messaging_sprint.id, 60.0, 84.0, ahead_on_last=True)
            + _backfill_snapshots(calendar_sprint.id, 84.0, 76.0, ahead_on_last=False)
        )
        session.add_all(snapshots)

        # Operational (project-scope) proposals — these belong to a single PM's
        # queue and must NOT appear at portfolio level.
        project_proposals = [
            Proposal(
                type="task_rebalance",
                state="pending_review",
                scope="project",
                stream_id=messaging.id,
                confidence="medium",
                reasoning="O4 (order status) has sat in review; pair Emma Fischer with Sarah to clear it before pulling O5.",
                content={"action": "reassign_review", "task": "O4 - status of orders", "to": "Sarah"},
                created_by_agent="planning-agent",
            ),
            Proposal(
                type="blocker_resolution",
                state="pending_review",
                scope="project",
                stream_id=messaging.id,
                confidence="low",
                reasoning="Silent order notifications (4116) is unestimated; split into a spike + impl before committing it to the sprint.",
                content={"action": "split", "task": "Support sending silent order notifications"},
                created_by_agent="planning-agent",
            ),
            Proposal(
                type="scope_cut",
                state="pending_review",
                scope="project",
                stream_id=calendar.id,
                confidence="high",
                reasoning="TP003 CDN POC (4111) is low-confidence and off the release-2.0 critical path; defer it to protect the security audit.",
                content={"action": "defer", "task": "TP003 - POC for CDN suggested solution"},
                created_by_agent="planning-agent",
            ),
            Proposal(
                type="blocker_resolution",
                state="pending_review",
                scope="project",
                stream_id=calendar.id,
                confidence="medium",
                reasoning="TP001 Loyalty DAL (4109) has been in progress 5 days — likely blocked on the EF migration split (4115). Sequence 4115 first.",
                content={"action": "sequence", "before": "Move EF migration", "then": "TP001 - Update DAL"},
                created_by_agent="planning-agent",
            ),
        ]

        # Escalations — above a single PM's altitude; surface ONLY at portfolio.
        escalations = [
            Proposal(
                type="cross_stream_dependency",
                state="pending_review",
                scope="portfolio",
                escalated=True,
                stream_id=None,  # cross-stream: belongs to no single PM queue
                confidence="medium",
                reasoning=(
                    "Release 2.0's security audit (Loyalty & Infra) needs iOS review bandwidth "
                    "that only Emma Fischer has — currently on Storefront. Moving her for one "
                    "sprint slips Storefront's O1.3 but de-risks the audit. Cross-stream call."
                ),
                content={
                    "move": "Emma Fischer",
                    "from": "Storefront",
                    "to": "Loyalty & Infra",
                    "duration": "1 sprint",
                },
                created_by_agent="portfolio-agent",
            ),
            Proposal(
                type="release_slip",
                state="pending_review",
                scope="stream",
                escalated=True,
                stream_id=calendar.id,
                confidence="high",
                reasoning=(
                    "Loyalty & Infra release 2.0 will slip ~1 week given open audit findings. "
                    "Accepting the slip vs. cutting audit scope exceeds the PM — escalating for a call."
                ),
                content={"stream": "Loyalty & Infra", "slip": "~1 week", "alternative": "cut audit scope"},
                created_by_agent="portfolio-agent",
            ),
        ]
        session.add_all(project_proposals + escalations)

        # Demo coding-agent runs: a living workforce — four merged (hours
        # saved > 0), one in flight, two PRs awaiting review.
        await session.flush()  # populate task ids
        redis_task = task_by_ext[4118]
        elastic_task = task_by_ext[4119]
        refactor_task = task_by_ext[4108]
        cdn_task = task_by_ext[4111]
        saved_task = task_by_ext[4113]
        hold_task = task_by_ext[4117]
        redis_task.status = "done"
        redis_task.estimated_hours = 10
        elastic_task.status = "done"
        elastic_task.estimated_hours = 14
        saved_task.estimated_hours = 6
        hold_task.estimated_hours = 4
        refactor_task.status = "in_progress"
        now = datetime.now(timezone.utc)
        demo_runs = [
            AgentRun(
                task_id=redis_task.id,
                status="merged",
                branch_name="feature/redis-sentinel",
                pr_id="481",
                pr_url="https://dev.azure.com/contoso/storefront/_git/services/pullrequest/481",
                cost_estimate=1.2,
                repository="storefront-services",
                created_at=now - timedelta(days=6),
                updated_at=now - timedelta(days=4),
            ),
            AgentRun(
                task_id=elastic_task.id,
                status="merged",
                branch_name="feature/elastic-logs",
                pr_id="487",
                pr_url="https://dev.azure.com/contoso/platform/_git/lib/pullrequest/487",
                cost_estimate=1.8,
                repository="platform-lib",
                created_at=now - timedelta(days=5),
                updated_at=now - timedelta(days=2),
            ),
            # Storefront too, so the sprint the dashboard opens on has an agent
            # share (issue #140) — 2 of its 8 done items.
            AgentRun(
                task_id=saved_task.id,
                status="merged",
                branch_name="feature/saved-addresses-picker",
                pr_id="476",
                pr_url="https://dev.azure.com/contoso/storefront/_git/services/pullrequest/476",
                cost_estimate=0.7,
                repository="storefront-services",
                created_at=now - timedelta(days=8),
                updated_at=now - timedelta(days=7),
            ),
            AgentRun(
                task_id=hold_task.id,
                status="merged",
                branch_name="feature/hold-status-flag",
                pr_id="479",
                pr_url="https://dev.azure.com/contoso/storefront/_git/services/pullrequest/479",
                cost_estimate=0.5,
                repository="storefront-services",
                created_at=now - timedelta(days=3),
                updated_at=now - timedelta(days=2),
            ),
            AgentRun(
                task_id=refactor_task.id,
                status="running",
                branch_name="feature/qa-phase-10",
                cost_estimate=0.4,
                repository="storefront-web",
                created_at=now - timedelta(hours=2),
            ),
            AgentRun(
                task_id=cdn_task.id,
                status="pr_open",
                branch_name="feature/cdn-poc",
                pr_id="492",
                pr_url="https://dev.azure.com/contoso/platform/_git/lib/pullrequest/492",
                cost_estimate=0.9,
                repository="platform-lib",
                created_at=now - timedelta(days=1),
            ),
        ]
        session.add_all(demo_runs)
        # The PR awaiting review is a decision too: #159's card on the Proposals
        # page and a row in every decision queue, built the way a green CI poll
        # builds it — one shape, CodingRunService.pr_proposal_for's.
        await session.flush()  # run ids first: the proposal's content names one
        cdn_run = demo_runs[-1]
        cdn_run.spec = {
            "task_id": cdn_task.id,
            "summary": f"Implement: {cdn_task.title}",
            "acceptance": [
                f"{cdn_task.title} behaves as described",
                "tests added/updated",
                "CI green",
            ],
            "target_dirs": ["platform_lib/cdn"],
            "include_tests": True,
            "notes": cdn_task.description,
        }
        cdn_run.result = {
            "summary": (
                "PoC step 1 for the CDN spike: the provider table and the "
                "origin-shield lookup, with a test. The TTFB measurement over "
                "the top 20 routes is the next commit."
            ),
            "diff": _CDN_DIFF,
            "diff_lines": sum(
                1
                for ln in _CDN_DIFF.splitlines()
                if ln.startswith("+") and not ln.startswith("+++")
            ),
            "criteria": [
                {
                    "text": cdn_run.spec["acceptance"][0],
                    "met": True,
                    "note": "The provider table and the origin-shield lookup the spike "
                    "needs are both in the diff.",
                },
                {
                    "text": cdn_run.spec["acceptance"][1],
                    "met": True,
                    "note": "test_origin_shield() asserts the emea mapping and the ashburn default.",
                },
                {
                    "text": cdn_run.spec["acceptance"][2],
                    "met": None,
                    "note": "A pipeline result is not in the diff; the CI poll decides.",
                },
            ],
            "spec_check_note": None,
        }
        cdn_proposal = pr_proposal_for(cdn_run)
        session.add(cdn_proposal)
        await session.flush()
        cdn_run.proposal_id = cdn_proposal.id

        # LLM ledger so the usage strip reads real (tokens + latency).
        llm_calls = [
            LLMCall(
                feature=f, model="llama-3.3-70b-versatile",
                prompt_tokens=p, completion_tokens=c,
                total_tokens=p + c, latency_ms=ms,
                created_at=now - timedelta(days=d, hours=h),
            )
            for f, p, c, ms, d, h in (
                ("autopilot", 2100, 340, 1840, 6, 1),
                ("autopilot", 1850, 290, 1610, 5, 3),
                ("coding", 4300, 910, 3220, 5, 1),
                ("planning", 2600, 410, 2080, 3, 6),
                ("coding", 3900, 860, 2950, 2, 2),
                ("standup", 900, 220, 1180, 1, 4),
                ("standup", 940, 205, 1210, 0, 6),
            )
        ]
        session.add_all(llm_calls)

        await session.commit()

        members_count = await session.scalar(select(func.count()).select_from(TeamMember))
        tasks_count = await session.scalar(select(func.count()).select_from(Task))
        streams_count = await session.scalar(select(func.count()).select_from(Stream))
        features_count = await session.scalar(select(func.count()).select_from(Feature))
        sprints_count = await session.scalar(select(func.count()).select_from(Sprint))
        snaps_count = await session.scalar(select(func.count()).select_from(ConfidenceSnapshot))
        proposals_count = await session.scalar(select(func.count()).select_from(Proposal))
        escalated_count = await session.scalar(
            select(func.count()).select_from(Proposal).where(
                Proposal.scope.in_(["stream", "portfolio"])
            )
        )
        print(
            f"✓ Seeded {members_count} members, {tasks_count} tasks, "
            f"{streams_count} streams, {features_count} features, "
            f"{sprints_count} sprints, "
            f"{snaps_count} confidence snapshots, {proposals_count} proposals "
            f"({escalated_count} escalations)."
        )


if __name__ == "__main__":
    asyncio.run(seed(if_empty="--if-empty" in sys.argv))
