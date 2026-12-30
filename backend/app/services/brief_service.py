"""Morning Brief service: live-data snapshot → Groq-written executive brief.

Assembles a snapshot from the SAME sources the executive endpoints use (stream
rollups, portfolio trend, AI-workforce stats, yesterday's completions, latest
standup, pending decisions), has Groq write the brief as strict JSON, and
upserts one :class:`Brief` per day. ``generate`` is idempotent per date so the
beat job and the "generate now" button never duplicate a day's brief.
"""

import json
import logging
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.tools import DatabaseTools
from app.api.v1.exec import _DECIDED, _summary, _task_id, linked_runs, task_titles
from app.config import team_today
from app.models.agent_run import AgentRun
from app.models.brief import Brief
from app.models.member_absence import MemberAbsence
from app.models.proposal import Proposal
from app.models.standup import StandupRound
from app.models.team import TeamMember
from app.services.confidence_service import ConfidenceService
from app.services.dashboard_service import DashboardService
from app.services.groq_client import groq_json
from app.services.stream_service import StreamService
from app.services.workforce_stats_service import WorkforceStatsService

logger = logging.getLogger(__name__)

# Telegram sendMessage caps at 4096 chars; stay comfortably under it.
_TELEGRAM_MAX_CHARS = 3500
# Webex caps a message at 7439 *bytes*; this slice counts characters, so leave
# headroom for multi-byte content (emoji, accents).
_WEBEX_MAX_CHARS = 7000

_BRIEF_SYSTEM_PROMPT = (
    "You are an AI delivery manager writing the daily morning brief for top "
    "management. Return ONLY a single valid JSON object. No markdown, no code "
    "fences, no prose outside the JSON. All strings must be plain text."
)

# Pending decisions older than this are flagged in the brief (same line #49
# draws on the Command Center). A constant, not a setting.
_PENDING_FLAG_AFTER_HOURS = 24
_OLDEST_SHOWN = 5
# Time off that touches this many days from today reaches the brief: what covers
# today is a section, what starts later is narrative context.
_OUT_WINDOW_DAYS = 7


def pending_summary(
    proposals: Sequence[Proposal],
    now: datetime | None = None,
    runs_by_proposal: Mapping[str, AgentRun] | None = None,
    titles: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Pure: pending proposals → per-type counts, >24h count, oldest few.

    ``runs_by_proposal`` (``linked_runs``) hands #159's verdict to the coding_pr
    sentences and ``titles`` (``task_titles``) the ticket's name — the queue's
    sentence; without them the rows read as they did before.
    """
    now = now or datetime.now(timezone.utc)
    runs, titles = runs_by_proposal or {}, titles or {}
    rows: list[dict[str, Any]] = []
    for p in proposals:
        run = runs.get(p.id)
        task_id = _task_id(p, run)
        created_at = p.created_at
        if created_at.tzinfo is None:  # naive driver (SQLite) is UTC
            created_at = created_at.replace(tzinfo=timezone.utc)
        rows.append(
            {
                "type": p.type,
                "summary": _summary(p, run, titles.get(task_id) if task_id else None),
                "age_hours": int((now - created_at).total_seconds() // 3600),
                "escalated": bool(p.escalated),
            }
        )
    ages = [r["age_hours"] for r in rows]
    return {
        "counts": dict(Counter(r["type"] for r in rows)),
        "over_24h": sum(a > _PENDING_FLAG_AFTER_HOURS for a in ages),
        "oldest_hours": max(ages) if ages else None,
        "oldest": sorted(rows, key=lambda r: -r["age_hours"])[:_OLDEST_SHOWN],
    }


class BriefService:
    """Assembles the snapshot, generates, and formats the morning brief."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    # ------------------------------------------------------------------
    # Snapshot assembly
    # ------------------------------------------------------------------
    async def _latest_standup_summary(self) -> dict[str, Any] | None:
        result = await self.db.execute(
            select(StandupRound)
            .where(StandupRound.status == "analyzed")
            .order_by(StandupRound.created_at.desc())
            .limit(1)
        )
        round_ = result.scalar_one_or_none()
        return round_.summary if round_ else None

    async def pending_decisions(self) -> dict[str, Any]:
        """The pending queue with age — feeds both the brief and ``/ask``."""
        result = await self.db.execute(
            select(Proposal)
            .where(Proposal.state == "pending_review")
            .order_by(Proposal.created_at)
        )
        proposals = result.scalars().all()
        runs = await linked_runs(self.db, proposals)
        return pending_summary(
            proposals, runs_by_proposal=runs, titles=await task_titles(self.db, proposals, runs)
        )

    async def decided_last_day(self) -> list[dict[str, Any]]:
        """Decided since yesterday — closes the loop ``pending_proposals`` opens.

        ``by`` is None when the system executed without a reviewer.
        """
        since = datetime.now(timezone.utc) - timedelta(hours=24)
        result = await self.db.execute(
            select(Proposal)
            .where(Proposal.state.in_(_DECIDED), Proposal.reviewed_at >= since)
            .order_by(Proposal.reviewed_at.desc())
            .limit(10)
        )
        proposals = result.scalars().all()
        runs = await linked_runs(self.db, proposals)
        titles = await task_titles(self.db, proposals, runs)
        out: list[dict[str, Any]] = []
        for p in proposals:
            run = runs.get(p.id)
            task_id = _task_id(p, run)
            out.append(
                {
                    "decision": p.state,
                    "type": p.type,
                    "by": p.reviewed_by,
                    "summary": _summary(p, run, titles.get(task_id) if task_id else None),
                }
            )
        return out

    async def scope_creep(self) -> dict[str, Any]:
        inv = await DashboardService(self.db).investment_profile()
        return {  # share is None with no active sprint or no points
            "sprint": inv.sprint_name,
            "unplanned_items": inv.unplanned_items,
            "unplanned_share": inv.unplanned_share,
        }

    async def who_is_out(self) -> dict[str, list[dict[str, Any]]]:
        """Dated time off touching the next week, split at the team's day.

        ``out_today`` covers today — the same day ``members_to_prompt`` and the
        capacity math read; ``out_soon`` starts after it.
        """
        today = team_today()
        rows = (
            await self.db.execute(
                select(MemberAbsence, TeamMember.name)
                .join(TeamMember, TeamMember.id == MemberAbsence.member_id)
                .where(
                    MemberAbsence.ends_on >= today,
                    MemberAbsence.starts_on <= today + timedelta(days=_OUT_WINDOW_DAYS),
                )
                .order_by(MemberAbsence.starts_on, TeamMember.name)
            )
        ).all()
        out: list[dict[str, Any]] = [
            {"member": n, "starts_on": a.starts_on, "ends_on": a.ends_on, "note": a.note}
            for a, n in rows
        ]
        return {
            "out_today": [r for r in out if r["starts_on"] <= today],
            "out_soon": [r for r in out if r["starts_on"] > today],
        }

    async def assemble_snapshot(self) -> dict[str, Any]:
        """Live delivery data the brief is written from (and nothing else)."""
        tools = DatabaseTools(self.db)
        confidence = ConfidenceService(self.db)
        stream_service = StreamService(self.db)

        streams = await stream_service.list_streams()
        stream_rollups: list[dict[str, Any]] = []
        for stream in streams:
            rollup = await confidence.get_stream_rollup(stream.id)
            stream_rollups.append({"name": stream.name, **rollup})

        return {
            "streams": stream_rollups,
            "portfolio_confidence": await confidence.get_portfolio_confidence(),
            "confidence_trend_7d": await confidence.get_portfolio_trend(7),
            "active_sprint": await tools.get_sprint_status(),
            "completed_last_day": await tools.get_completed_tasks(since_days=1),
            "ai_workforce": await WorkforceStatsService(self.db).get_stats(),
            "latest_standup": await self._latest_standup_summary(),
            "pending_proposals": await self.pending_decisions(),
            "decided_last_day": await self.decided_last_day(),
            "scope_creep": await self.scope_creep(),
            "time_off": await self.who_is_out(),
        }

    # ------------------------------------------------------------------
    # Generation (idempotent per date)
    # ------------------------------------------------------------------
    @staticmethod
    def _build_prompt(on_date: date, snapshot: dict[str, Any]) -> str:
        return (
            f"Write the morning brief for {on_date.isoformat()} from the live "
            "delivery data below.\n\n"
            f"LIVE DELIVERY DATA:\n{json.dumps(snapshot, default=str)}\n\n"
            "Return ONLY a JSON object with this exact shape:\n"
            "{\n"
            '  "headline": "one-sentence executive headline",\n'
            '  "shipped": ["work completed in the last day"],\n'
            '  "ai_delivered": ["what the AI workforce shipped or has in flight"],\n'
            '  "risks": ["risk or declining-health statement (scope_creep.unplanned_share at or above 20 is one)"],\n'
            '  "needs_decision": ["decision waiting on the executive — lead with each '
            "pending_proposals.oldest entry aged over 24h as "
            "“⚠️ <type> waiting <age_hours>h: <summary>”\"],\\n"
            '  "decided": ["<decision> by <who>: <what>"],\n'
            '  "out": ["who is out today — restate each time_off.out_today entry as '
            '  "<name> — <note or \'out\'> until <ends_on>"],\n'
            '  "numbers": {"short label": "value"},\n'
            '  "narrative": "3-5 sentence plain-text executive narrative"\n'
            "}\n"
            "For `decided`, restate each `decided_last_day` entry as "
            "`<decision> by <by>: <summary>` (\"the system\" when `by` is null); "
            "use [] when it is empty. `time_off.out_soon` (leave starting later "
            "this week) is context for the narrative only. "
            "Use [] for empty lists and {} for empty numbers. Base every "
            "statement strictly on the data above. If the data is sparse or "
            "shows little activity, say so plainly — do not invent activity."
        )

    async def get_for_date(self, on_date: date) -> Brief | None:
        result = await self.db.execute(
            select(Brief).where(Brief.brief_date == on_date)
        )
        return result.scalar_one_or_none()

    async def latest(self) -> Brief | None:
        """The newest brief, or None when none exists yet."""
        result = await self.db.execute(
            select(Brief).order_by(Brief.brief_date.desc()).limit(1)
        )
        return result.scalar_one_or_none()

    async def generate(
        self, on_date: date | None = None, force: bool = False
    ) -> Brief:
        """Upsert the brief for ``on_date`` (today by default).

        Idempotent per date: an existing brief is returned unchanged unless
        ``force`` is set (the "generate now" button), which rewrites it in
        place — same row, same id, so notification dedupe keys stay stable.
        The caller owns the commit.
        """
        on_date = on_date or team_today()
        brief = await self.get_for_date(on_date)
        if brief is not None and not force:
            return brief

        snapshot = await self.assemble_snapshot()
        quiet = self.quiet_morning(snapshot)
        data = await groq_json(
            self._build_prompt(on_date, snapshot), _BRIEF_SYSTEM_PROMPT, feature="brief"
        )

        if brief is None:
            brief = Brief(brief_date=on_date)
            self.db.add(brief)
        brief.headline = data.get("headline")
        brief.content = {
            "shipped": data.get("shipped", []),
            "ai_delivered": data.get("ai_delivered", []),
            "risks": data.get("risks", []),
            "needs_decision": data.get("needs_decision", []),
            "decided": data.get("decided", []),
            "out": data.get("out", []),
            "numbers": data.get("numbers", {}),
            "narrative": data.get("narrative", ""),
            # Computed, not written: the push gate reads it (brief_tasks).
            "quiet": quiet,
        }
        await self.db.flush()
        logger.info("Generated morning brief for %s (%s)", on_date, brief.id)
        return brief

    @staticmethod
    def quiet_morning(snapshot: dict[str, Any]) -> bool:
        """Nothing happened since yesterday — the weekly report's rule applies.

        News is work completed, a decision waiting or taken, somebody out, an
        agent run. The sprint's standing numbers are not news: a morning with
        none of the above has nothing to say, and the push is withheld.
        """
        return not (
            snapshot.get("completed_last_day")
            or snapshot.get("decided_last_day")
            or snapshot.get("pending_proposals", {}).get("counts")
            or snapshot.get("time_off", {}).get("out_today")
            or snapshot.get("ai_workforce", {}).get("runs_today")
        )

    # ------------------------------------------------------------------
    # Telegram formatting (plain text — TelegramClient sends no parse_mode)
    # ------------------------------------------------------------------
    @staticmethod
    def _sections(content: dict[str, Any]) -> list[tuple[str, list[str]]]:
        """Ordered (title, items) pairs every renderer prints; empty ones skip."""
        return [
            ("Out today", content.get("out") or []),
            ("Shipped", content.get("shipped") or []),
            ("AI workforce", content.get("ai_delivered") or []),
            ("Risks", content.get("risks") or []),
            ("Needs your decision", content.get("needs_decision") or []),
            ("Decided", content.get("decided") or []),
        ]

    @staticmethod
    def to_telegram_text(brief: Brief) -> str:
        content = brief.content or {}
        lines: list[str] = [f"☀️ Morning brief — {brief.brief_date}"]
        if brief.headline:
            lines.append(brief.headline)

        for title, items in BriefService._sections(content):
            if not items:
                continue
            lines.append("")
            lines.append(f"{title}:")
            lines.extend(f"• {item}" for item in items)

        numbers = content.get("numbers") or {}
        if numbers:
            lines.append("")
            lines.append(
                "Numbers: " + " · ".join(f"{k}: {v}" for k, v in numbers.items())
            )

        narrative = content.get("narrative")
        if narrative:
            lines.append("")
            lines.append(narrative)

        return "\n".join(lines)[:_TELEGRAM_MAX_CHARS]

    # ------------------------------------------------------------------
    # Webex formatting (real markdown — WebexClient sends the `markdown` field)
    # ------------------------------------------------------------------
    @staticmethod
    def to_webex_markdown(brief: Brief) -> str:
        content = brief.content or {}
        lines: list[str] = [f"☀️ **Morning brief — {brief.brief_date}**"]
        if brief.headline:
            lines.append(brief.headline)

        for title, items in BriefService._sections(content):
            if not items:
                continue
            lines.append("")
            lines.append(f"**{title}**")
            lines.extend(f"- {item}" for item in items)

        numbers = content.get("numbers") or {}
        if numbers:
            lines.append("")
            lines.append(
                "**Numbers:** " + " · ".join(f"{k}: {v}" for k, v in numbers.items())
            )

        narrative = content.get("narrative")
        if narrative:
            lines.append("")
            lines.append(narrative)

        return "\n".join(lines)[:_WEBEX_MAX_CHARS]

    @staticmethod
    def to_slack_text(webex_markdown: str) -> str:
        """Slack mrkdwn from the Webex brief text: [label](url) → <url|label>, **bold** → *bold*."""
        return re.sub(r"\[([^\]]+)\]\((\S+?)\)", r"<\2|\1>", webex_markdown).replace("**", "*")

    # ------------------------------------------------------------------
    # Plain markdown export (wiki/status-doc pasting — no transport cap)
    # ------------------------------------------------------------------
    @staticmethod
    def to_markdown(brief: Brief) -> str:
        content = brief.content or {}
        lines: list[str] = [f"# Morning brief — {brief.brief_date}"]
        if brief.headline:
            lines.append(f"**{brief.headline}**")

        for title, items in BriefService._sections(content):
            if not items:
                continue
            lines.append(f"\n## {title}")
            lines.extend(f"- {item}" for item in items)

        numbers = content.get("numbers") or {}
        if numbers:
            lines.append("\n## Numbers")
            lines.extend(f"- {k}: {v}" for k, v in numbers.items())

        narrative = content.get("narrative")
        if narrative:
            lines.append(f"\n## Narrative\n{narrative}")

        return "\n".join(lines)
