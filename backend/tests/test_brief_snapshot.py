"""Pure tests for the brief snapshot's scope-creep block (issue #93),
decided-last-day block (issue #100), pending-decisions block (issue #104) and
the time-off block (issue #137).

No network, no DB: ``DashboardService.investment_profile`` is stubbed, and so
are the rest of ``assemble_snapshot``'s collaborators.
"""

from datetime import date, datetime, timedelta, timezone

from sqlalchemy.dialects import postgresql

import app.services.brief_service as brief_service_module
from app.agents.tools import DatabaseTools
from app.models.agent_run import AgentRun
from app.models.member_absence import MemberAbsence
from app.models.proposal import Proposal
from app.schemas.dashboard import InvestmentProfileResponse
from app.services.ask_service import AskService
from app.services.brief_service import BriefService, pending_summary
from app.services.confidence_service import ConfidenceService
from app.services.dashboard_service import DashboardService
from app.services.stream_service import StreamService
from app.services.workforce_stats_service import WorkforceStatsService
from test_brief_markdown import make_brief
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

    time_off = {"out_today": [{"member": "Sarah Chen"}], "out_soon": []}  # issue #137

    async def who_is_out(self):
        return time_off

    monkeypatch.setattr(StreamService, "list_streams", no_streams)
    monkeypatch.setattr(DashboardService, "investment_profile", investment_profile)
    monkeypatch.setattr(BriefService, "who_is_out", who_is_out)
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
    assert snapshot["time_off"] == time_off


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
        (BriefService, "who_is_out"),
    ]:
        monkeypatch.setattr(owner, name, nothing)

    snapshot = await AskService(FakeDB([])).assemble_snapshot()
    assert snapshot["decided_last_day"] == decided
    assert snapshot["scope_creep"] == creep


# ---------------------------------------------------------------- issue #137

_SUNDAY = date(2026, 12, 13)


def _absence(starts_on: date, ends_on: date, note="vacation") -> MemberAbsence:
    return MemberAbsence(member_id="m1", starts_on=starts_on, ends_on=ends_on, note=note)


async def test_who_is_out_splits_at_the_teams_day(monkeypatch):
    monkeypatch.setattr(brief_service_module, "team_today", lambda: _SUNDAY)
    rows = [
        (_absence(date(2026, 12, 15), date(2026, 12, 18), note="sick"), "Aisha Khan"),  # starts later
        (_absence(date(2026, 12, 11), date(2026, 12, 15)), "Sarah Chen"),  # Fri → next Tue
        (_absence(_SUNDAY, _SUNDAY), "Marcus Webb"),  # today only
    ]
    db = FakeDB([FakeResult(rows)])
    out = await BriefService(db).who_is_out()
    assert [r["member"] for r in out["out_today"]] == ["Sarah Chen", "Marcus Webb"]  # starts_on order
    assert out["out_today"][0] == {
        "member": "Sarah Chen",
        "starts_on": date(2026, 12, 11),
        "ends_on": date(2026, 12, 15),
        "note": "vacation",
    }
    assert [r["member"] for r in out["out_soon"]] == ["Aisha Khan"]
    assert db._results == []  # exactly one query for both lists


async def test_who_is_out_with_nothing_recorded():
    assert await BriefService(FakeDB([FakeResult([])])).who_is_out() == {"out_today": [], "out_soon": []}


def test_prompt_asks_for_the_out_section():
    prompt = BriefService._build_prompt(date(2026, 12, 6), {})
    assert '"out": [' in prompt
    assert "time_off.out_today" in prompt and "time_off.out_soon" in prompt


def test_every_renderer_leads_with_out_today():
    line = "Sarah Chen — vacation until 2026-12-15"
    brief = make_brief()
    brief.content["out"] = [line]
    tg = BriefService.to_telegram_text(brief)
    assert f"Out today:\n• {line}" in tg and tg.index("Out today:") < tg.index("Shipped:")
    wx = BriefService.to_webex_markdown(brief)
    assert f"**Out today**\n- {line}" in wx and wx.index("**Out today**") < wx.index("**Shipped**")
    md = BriefService.to_markdown(brief)
    assert f"## Out today\n- {line}" in md and md.index("## Out today") < md.index("## Shipped")
    # Briefs written before the key existed: no section in any renderer.
    for out in (BriefService.to_telegram_text(make_brief()), BriefService.to_webex_markdown(make_brief()),
                BriefService.to_markdown(make_brief())):
        assert "Out today" not in out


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
    db = FakeDB([FakeResult(rows), FakeResult([])])
    out = await BriefService(db).decided_last_day()
    assert [d["decision"] for d in out] == ["approved", "rejected"]
    assert out[0] == {
        "decision": "approved",
        "type": "scope_cut",
        "by": "mahmoud",
        "summary": "Scope creep in Sprint 2403 is at 21%.",
    }
    assert out[1]["by"] is None and out[1]["summary"] == "Task assignment"  # no reasoning → type
    assert db._results == []  # exactly two queries: the proposals, their linked runs


_GRADED = [
    {"text": "Endpoint behaves as described", "met": True, "note": ""},
    {"text": "Tests added/updated", "met": True, "note": ""},
    {"text": "CI green", "met": None, "note": "only the pipeline can show it"},
]
_VERDICT = " — spec check: 2 of 3 criteria met"


class _CaptureDB(FakeDB):
    """FakeDB that also keeps every statement, compiled to SQL for the pins."""

    def __init__(self, results):
        super().__init__(results)
        self.queries: list[str] = []

    async def execute(self, query):
        self.queries.append(
            str(query.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
        )
        return await super().execute(query)


async def test_decided_last_day_carries_the_verdict_and_the_ticket_of_an_approved_pr():
    pr = _decided_proposal(type="coding_pr", id="p1", reasoning=None)
    # No task_id in the content: the title comes through the run's.
    run = AgentRun(
        id="r1", task_id="t1", status="merged", proposal_id="p1", result={"criteria": _GRADED}
    )
    db = FakeDB([FakeResult([pr]), FakeResult([run]), FakeResult([("t1", "CDN PoC")])])
    out = await BriefService(db).decided_last_day()
    assert out[0]["summary"] == f"Merge the approved AI pull request for 'CDN PoC'{_VERDICT}"
    assert db._results == []  # three queries: the proposals, their runs, the titles


async def test_pending_decisions_hands_the_linked_runs_and_titles_to_the_oldest_rows():
    pr = _pending(30, id="p1", type="coding_pr", reasoning=None)
    pr.content = {"task_id": "t1"}  # the content's task id wins over the run's
    plain = _pending(2, id="p2")  # a scope cut has no run and no task: its sentence is unchanged
    run = AgentRun(
        id="r1", task_id="other", status="pr_open", proposal_id="p1", result={"criteria": _GRADED}
    )
    db = _CaptureDB([FakeResult([pr, plain]), FakeResult([run]), FakeResult([("t1", "CDN PoC")])])
    out = await BriefService(db).pending_decisions()
    assert out["counts"] == {"coding_pr": 1, "scope_cut": 1}
    assert out["oldest"][0]["summary"] == f"Review the AI pull request for 'CDN PoC'{_VERDICT}"
    assert out["oldest"][1]["summary"] == "Sprint 2405 unplanned share is 24%."
    assert "agent_runs.proposal_id IN ('p1', 'p2')" in db.queries[1]
    assert "tasks.id IN ('t1')" in db.queries[2]  # only the task the coding PR names
    assert db._results == []  # exactly three queries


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
