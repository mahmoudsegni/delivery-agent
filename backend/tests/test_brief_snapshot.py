"""Pure tests for the brief snapshot's scope-creep block (issue #93),
decided-last-day block (issue #100) and pending-decisions block (issue #104).

No network, no DB: ``DashboardService.investment_profile`` is stubbed, and so
are the rest of ``assemble_snapshot``'s collaborators.
"""

from datetime import date, datetime, timedelta, timezone

from app.agents.tools import DatabaseTools
from app.models.proposal import Proposal
from app.schemas.dashboard import InvestmentProfileResponse
from app.services.ask_service import AskService
from app.services.brief_service import BriefService, pending_summary
from app.services.confidence_service import ConfidenceService
from app.services.dashboard_service import DashboardService
from app.services.stream_service import StreamService
from app.services.workforce_stats_service import WorkforceStatsService
from test_release_notes import FakeDB, FakeResult


def _profile(**kw) -> InvestmentProfileResponse:
    empty = dict(rows=[], sprint_id=None, sprint_name=None, total_points=0.0)
    return InvestmentProfileResponse(**{**empty, **kw})


async def test_scope_creep_carries_the_active_sprints_unplanned_share(monkeypatch):
    async def investment_profile(self, sprint_id=None):
        return _profile(
            sprint_id="s1",
            sprint_name="Sprint 2405",
            total_points=130.0,
            unplanned_items=3,
            unplanned_points=28.0,
            unplanned_share=21.5,
        )

    monkeypatch.setattr(DashboardService, "investment_profile", investment_profile)
    out = await BriefService(FakeDB([])).scope_creep()
    assert out == {"sprint": "Sprint 2405", "unplanned_items": 3, "unplanned_share": 21.5}


async def test_scope_creep_without_an_active_sprint_has_no_share(monkeypatch):
    async def investment_profile(self, sprint_id=None):
        return _profile()

    monkeypatch.setattr(DashboardService, "investment_profile", investment_profile)
    assert await BriefService(FakeDB([])).scope_creep() == {
        "sprint": None,
        "unplanned_items": 0,
        "unplanned_share": None,
    }


async def test_assemble_snapshot_carries_scope_creep(monkeypatch):
    async def nothing(self, *args, **kwargs):
        return None

    async def no_streams(self):
        return []

    async def investment_profile(self, sprint_id=None):
        return _profile(unplanned_share=21.5)

    monkeypatch.setattr(StreamService, "list_streams", no_streams)
    monkeypatch.setattr(DashboardService, "investment_profile", investment_profile)
    for owner, name in [
        (ConfidenceService, "get_portfolio_confidence"),
        (ConfidenceService, "get_portfolio_trend"),
        (DatabaseTools, "get_sprint_status"),
        (DatabaseTools, "get_completed_tasks"),
        (WorkforceStatsService, "get_stats"),
        (BriefService, "_latest_standup_summary"),
        (BriefService, "pending_decisions"),
        (BriefService, "decided_last_day"),
    ]:
        monkeypatch.setattr(owner, name, nothing)

    snapshot = await BriefService(FakeDB([])).assemble_snapshot()
    assert snapshot["scope_creep"] == {"sprint": None, "unplanned_items": 0, "unplanned_share": 21.5}


async def test_ask_snapshot_carries_decided_last_day_and_scope_creep(monkeypatch):
    """/ask carries the brief's decided-last-day and scope-creep reads (issue #103)."""
    async def nothing(self, *args, **kwargs):
        return None

    async def no_streams(self):
        return []

    decided, creep = [{"decision": "approved", "type": "scope_cut"}], {"unplanned_share": 21.5}

    async def _decided(self):
        return decided

    async def _creep(self):
        return creep

    monkeypatch.setattr(StreamService, "list_streams", no_streams)
    monkeypatch.setattr(BriefService, "decided_last_day", _decided)
    monkeypatch.setattr(BriefService, "scope_creep", _creep)
    for owner, name in [
        (ConfidenceService, "get_portfolio_confidence"),
        (ConfidenceService, "get_portfolio_trend"),
        (DatabaseTools, "get_sprint_status"),
        (DatabaseTools, "get_team_capacity"),
        (DatabaseTools, "get_completed_tasks"),
        (DatabaseTools, "get_backlog_items"),
        (WorkforceStatsService, "get_stats"),
        (AskService, "_latest_standup_summary"),
        (BriefService, "pending_decisions"),
    ]:
        monkeypatch.setattr(owner, name, nothing)

    snapshot = await AskService(FakeDB([])).assemble_snapshot()
    assert snapshot["decided_last_day"] == decided
    assert snapshot["scope_creep"] == creep


def _decided_proposal(**kw) -> Proposal:
    return Proposal(
        **{
            "type": "scope_cut",
            "state": "approved",
            "reviewed_at": datetime.now(timezone.utc) - timedelta(hours=2),
            "reviewed_by": "mahmoud",
            "reasoning": "Scope creep in Sprint 2403 is at 21%.\nCut the loyalty batch.",
            **kw,
        }
    )


async def test_decided_last_day_lists_what_was_decided_and_by_whom():
    rows = [
        _decided_proposal(),
        _decided_proposal(state="rejected", type="task_assignment", reviewed_by=None, reasoning=None),
    ]
    db = FakeDB([FakeResult(rows)])
    out = await BriefService(db).decided_last_day()
    assert [d["decision"] for d in out] == ["approved", "rejected"]
    assert out[0] == {
        "decision": "approved",
        "type": "scope_cut",
        "by": "mahmoud",
        "summary": "Scope creep in Sprint 2403 is at 21%.",
    }
    assert out[1]["by"] is None and out[1]["summary"] == "Task assignment"  # no reasoning → type
    assert db._results == []  # exactly one query


def test_prompt_asks_for_the_decided_section():
    prompt = BriefService._build_prompt(date(2026, 12, 6), {"decided_last_day": []})
    assert '"decided": [' in prompt
    assert "decided_last_day" in prompt


_NOW = datetime(2026, 12, 6, 12, tzinfo=timezone.utc)


def _pending(hours: int, **kw) -> Proposal:
    kw.setdefault("type", "scope_cut")
    kw.setdefault("reasoning", "Sprint 2405 unplanned share is 24%.\nCut the loyalty batch.")
    return Proposal(
        state="pending_review",
        created_at=_NOW - timedelta(hours=hours),
        **kw,
    )


def test_pending_summary_counts_ages_and_names_the_oldest():
    out = pending_summary(
        [
            _pending(2),
            _pending(25, type="retro_digest", escalated=True),
            _pending(50, type="retro_digest", reasoning=None),
        ],
        now=_NOW,
    )
    assert out["counts"] == {"scope_cut": 1, "retro_digest": 2}
    assert out["over_24h"] == 2
    assert out["oldest_hours"] == 50
    assert out["oldest"][0] == {
        "type": "retro_digest",
        "summary": "Retro digest",  # no reasoning → type
        "age_hours": 50,
        "escalated": False,
    }
    assert out["oldest"][1]["escalated"] is True and out["oldest"][1]["age_hours"] == 25


def test_pending_summary_with_nothing_pending():
    assert pending_summary([], now=_NOW) == {
        "counts": {},
        "over_24h": 0,
        "oldest_hours": None,
        "oldest": [],
    }


def test_pending_summary_caps_the_oldest_list_at_five():
    out = pending_summary([_pending(h) for h in (1, 10, 20, 30, 40, 50, 60)], now=_NOW)
    assert [r["age_hours"] for r in out["oldest"]] == [60, 50, 40, 30, 20]
    assert out["counts"] == {"scope_cut": 7} and out["over_24h"] == 4


def test_prompt_tells_the_writer_to_flag_decisions_waiting_over_24h():
    prompt = BriefService._build_prompt(date(2026, 12, 6), {})
    assert "pending_proposals.oldest" in prompt and "waiting <age_hours>h" in prompt
