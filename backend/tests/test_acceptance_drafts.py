"""Backlog drafts (issue #154): the LLM drafts a description + acceptance
criteria for the unrefined items; approving the proposal writes them.

No network, no DB: the analysis runs with ``_ai`` / ``_save`` faked on the
service over a session that answers two canned results; the executor runs over
a session that answers the task list and a provider that records its calls;
the three cloud providers go through the sibling provider tests' fake transports.
"""
import asyncio
import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from app.api.v1.agent import AgentAnalysisService
from app.config import settings
from app.database import get_db
from app.integrations.task_provider import ExternalTaskUpdate
from app.main import app
from app.models.proposal import Proposal
from app.models.task import Task
from app.services import groq_client, proposal_executor
from app.services.agent_analysis_service import _drafts_text
from test_github_provider import issue as gh_issue
from test_grooming_route import override
from test_jira_provider import issue as jira_issue
from test_linear_provider import FakeLinear, node
from test_telegram_commands import FakeResult, FakeSession
from test_tracker_moves import FakeGitHub, FakeJira, FakeProvider


# --- the analysis ------------------------------------------------------------------


class StmtSession(FakeSession):
    """test_telegram_commands.FakeSession, keeping the compiled statements."""

    def __init__(self, results):
        super().__init__(results)
        self.stmts = []

    async def execute(self, stmt):
        self.stmts.append(str(stmt))
        return await super().execute(stmt)


def row(ext, title, priority="medium", order=0, description=None, wit=None):
    return Task(title=title, status="todo", priority=priority, priority_order=order,
                description=description, work_item_type=wit, external_id=ext)


@pytest.fixture
def saved(monkeypatch):
    """``_ai`` answers from ``answers`` (set per test); ``_save`` records and returns an id."""
    calls = {"ai": [], "save": [], "answers": {}}

    async def fake_ai(self, prompt, system):
        calls["ai"].append(prompt)
        return calls["answers"], calls.get("note")

    async def fake_save(self, kind, summary, report, confidence, reasoning=None):
        calls["save"].append((kind, summary, report, confidence, reasoning))
        return "p1"

    monkeypatch.setattr(AgentAnalysisService, "_ai", fake_ai)
    monkeypatch.setattr(AgentAnalysisService, "_save", fake_save)
    return calls


def service(rows):
    return AgentAnalysisService(StmtSession([FakeResult(scalar=None), FakeResult(rows=rows)]))


async def test_drafts_the_unrefined_items_by_priority_and_drops_what_the_model_invents(saved):
    s = service([
        row("4131", "Storefront badges", "medium", 1),
        row("4132", "Rate-limit webhook", "high", 1, description="typed"),
        row("4133", "Loyalty epic", "low", 1, wit="Epic"),
        row("4130", "Fix loyalty rounding", "high", 2),
        row("4134", "Migrate icons", "low", 2),
    ])
    saved["answers"] = {"items": [
        {"item": " #4131 ", "description": " D2 ", "acceptance_criteria": ["a", " b", ""]},
        {"item": "#4130", "description": "D1", "acceptance_criteria": []},
        {"item": "#4134", "description": "D4", "acceptance_criteria": "a; b"},  # not a list -> no criteria
        {"item": "#4130", "description": "DUP"},  # a repeated id keeps its first draft
        {"item": "#9999", "description": "invented"},
        {"item": "#4132", "description": "already described"},
        {"item": "#4133", "description": "", "acceptance_criteria": ["x"]},  # criteria alone
        "junk",
    ]}
    out = await s.draft_acceptance_criteria()
    report = out["report"]
    assert out["proposal_id"] == "p1" and report["unrefined"] == 4  # the Epic counts, as on the chip
    assert [(i["item"], i["description"], i["acceptance_criteria"]) for i in report["items"]] == [
        ("#4130", "D1", []), ("#4131", "D2", ["a", "b"]), ("#4134", "D4", []),  # priority order, not the model's
    ]
    assert report["id"].startswith("REFINE-")
    sql = s.db.stmts[1]
    assert "WHERE tasks.status != " in sql
    prompt = saved["ai"][0]
    assert prompt.startswith("Draft acceptance criteria for these backlog items")
    assert "Fix loyalty rounding" in prompt and "Loyalty epic" in prompt
    assert "Rate-limit webhook" not in prompt and "#9999" not in prompt
    kind, summary, saved_report, confidence, reasoning = saved["save"][0]
    assert (kind, saved_report, confidence) == ("acceptance_drafts", report, "medium")
    assert summary == ("#4130 Fix loyalty rounding\nD1\n\n#4131 Storefront badges\nD2\nAcceptance criteria:\n- a\n- b"
                       "\n\n#4134 Migrate icons\nD4")
    assert reasoning == ("3 of 4 unrefined item(s) drafted — approve to write the description and "
                         "acceptance criteria; the draft is on the proposal.")


async def test_at_most_five_items_are_drafted_the_top_priority_first(saved):
    rows = [row(str(4140 + i), f"T{i}", "medium", i) for i in range(7)]
    saved["answers"] = {"items": [{"item": f"#{4140 + i}", "description": f"D{i}"} for i in range(7)]}
    report = (await service(rows).draft_acceptance_criteria())["report"]
    assert [i["item"] for i in report["items"]] == [f"#{n}" for n in range(4140, 4145)]
    assert "#4145" not in saved["ai"][0]
    assert saved["save"][0][4].startswith("5 of 7 unrefined item(s) drafted")


async def test_nothing_unrefined_raises_before_anything_is_saved(saved):
    s = service([row("4130", "Typed", description="already"), row("4131", "Done", description="x")])
    with pytest.raises(ValueError, match="No unrefined backlog items"):
        await s.draft_acceptance_criteria()
    assert saved["ai"] == [] and saved["save"] == []


async def test_a_task_id_drafts_that_one_item_and_nothing_else(saved):
    target = row("4131", "Storefront badges", "low", 1)
    target.id = "t-4131"
    s = service(
        [
            row("4130", "Fix loyalty rounding", "high", 1),
            target,
            row("4132", "Rate-limit webhook", "critical", 1, description="typed"),
        ]
    )
    saved["answers"] = {
        "items": [
            {"item": "#4131", "description": "D1", "acceptance_criteria": ["a"]},
            {"item": "#4130", "description": "D0", "acceptance_criteria": []},
        ]
    }
    report = (await s.draft_acceptance_criteria("t-4131"))["report"]
    # the model's #4130 draft is dropped: the high-priority item was not a candidate
    assert [(i["item"], i["task_id"]) for i in report["items"]] == [("#4131", "t-4131")]
    assert report["unrefined"] == 2  # the chip's number, not the draft's
    prompt = saved["ai"][0]
    assert "Storefront badges" in prompt and "Fix loyalty rounding" not in prompt
    assert saved["save"][0][4].startswith("1 of 2 unrefined item(s) drafted")


async def test_a_task_id_outside_the_unrefined_set_raises_and_saves_nothing(saved):
    described = row("4130", "Typed", description="already")
    described.id = "t-4130"
    rows = [described, row("4131", "Blank")]
    for task_id in ("t-4130", "t-9999"):
        with pytest.raises(ValueError, match=f"Task {task_id} is not an unrefined item"):
            await service(rows).draft_acceptance_criteria(task_id)
    assert saved["ai"] == [] and saved["save"] == []


async def test_an_empty_model_answer_raises_with_its_note(saved):
    saved["note"] = "AI suggestions unavailable (down). Facts below are from live data."
    with pytest.raises(ValueError, match="AI suggestions unavailable"):
        await service([row("4130", "Blank")]).draft_acceptance_criteria()
    assert saved["save"] == []


async def test_the_drafts_id_is_dated_on_the_team_day(saved, monkeypatch):
    monkeypatch.setattr(settings, "beat_timezone", "Asia/Tokyo")
    monkeypatch.setattr(
        AgentAnalysisService,
        "_data_as_of",
        AsyncMock(return_value=datetime(2031, 1, 4, 15, 30, tzinfo=timezone.utc)),
    )
    saved["answers"] = {
        "items": [{"item": "#4131", "description": "D", "acceptance_criteria": ["a"]}]
    }

    s = AgentAnalysisService(StmtSession([FakeResult(rows=[row("4131", "Storefront badges")])]))
    report = (await s.draft_acceptance_criteria())["report"]

    assert report["id"] == "REFINE-20310105"  # 15:30Z on the 4th is the 5th in Tokyo


async def test_demo_mode_replays_the_three_seeded_unrefined_items(monkeypatch):
    async def no_usage(*a):
        return None

    monkeypatch.setattr(settings, "demo_mode", True)
    monkeypatch.setattr(groq_client, "_record_usage", no_usage)
    saved = []

    async def fake_save(self, kind, summary, report, confidence, reasoning=None):
        saved.append(summary)
        return "p1"

    monkeypatch.setattr(AgentAnalysisService, "_save", fake_save)  # the real _ai
    rows = [row(str(e), t) for e, t in ((4108, "Refactor and Create automation test cases Phase 10"),
                                        (4110, "TP002 - [Pulse] Documentation for CDN suggested solution"),
                                        (4121, "Order number generator on DB"))]
    report = (await service(rows).draft_acceptance_criteria())["report"]
    assert [i["item"] for i in report["items"]] == ["#4108", "#4110", "#4121"]
    assert all(i["description"] and len(i["acceptance_criteria"]) >= 2 for i in report["items"])
    assert saved and "Phase 10" in saved[0]


# --- the executor ------------------------------------------------------------------


def drafts_proposal(items=None):
    return Proposal(
        type="acceptance_drafts", state="approved", confidence="medium",
        content={"content": "draft", "report": {"items": items or [
            {"item": "#42", "task_id": "t42", "title": "T 42", "description": "D", "acceptance_criteria": ["a", "b"]},
            {"item": "#8d", "task_id": "t8d", "title": "T 8d", "description": "D8", "acceptance_criteria": []},
            {"item": "#43", "task_id": "t43", "title": "T 43", "description": "D3", "acceptance_criteria": []},
        ]}},
    )


def tasks():
    """#42 on the tracker, #8d local-only, #43 described since the draft."""
    return [Task(id="t42", title="T 42", external_id="42", description=None),
            Task(id="t8d", title="T 8d", external_id=None, description="  "),
            Task(id="t43", title="T 43", external_id="43", description="typed meanwhile")]


def session(rows):
    return FakeSession([FakeResult(rows=rows)])


@pytest.fixture
def github(monkeypatch):
    provider = FakeProvider()
    monkeypatch.setattr(settings, "integration_provider", "github")
    monkeypatch.setattr(settings, "push_enabled", True)
    monkeypatch.setattr(proposal_executor, "get_task_provider", lambda: provider)
    return provider


async def test_approval_writes_the_drafts_and_pushes_tracker_items(github):
    p = drafts_proposal()
    rows = tasks()
    await proposal_executor.execute(p, "mahmoud", session(rows))
    assert p.state == "executed"
    r = p.execution_result
    assert (r["action"], r["written"], r["pushed"]) == (
        "write_acceptance_drafts", ["#42", "#8d"], ["#42"],  # the local-only item is not pushed
    )
    assert r["skipped"] == ["#43: already has a description"] and r["failed"] == [] and "note" not in r
    t42, t8d, t43 = rows
    assert t42.description == "D" and t42.acceptance_criteria == "- a\n- b"
    assert t8d.description == "D8" and t8d.acceptance_criteria is None
    assert t43.description == "typed meanwhile"
    assert github.calls == [("42", ExternalTaskUpdate(description="D", acceptance_criteria="- a\n- b"))]


async def test_written_drafts_rearm_a_skipped_item(monkeypatch):
    monkeypatch.setattr(settings, "push_enabled", False)
    rows = tasks()
    for t in rows:
        t.autopilot_state = "skipped"  # the autopilot refused each while it was undescribed
    await proposal_executor.execute(drafts_proposal(), "mahmoud", session(rows))
    t42, t8d, t43 = rows
    assert (t42.autopilot_state, t8d.autopilot_state) == (None, None)
    assert t43.autopilot_state == "skipped"  # not written: described since the draft


async def test_push_off_writes_locally_with_an_honest_note(monkeypatch, github):
    monkeypatch.setattr(settings, "push_enabled", False)
    p = drafts_proposal()
    await proposal_executor.execute(p, "mahmoud", session(tasks()))
    assert p.state == "executed" and p.execution_result["written"] == ["#42", "#8d"]
    assert github.calls == [] and "pushed" not in p.execution_result
    assert p.execution_result["note"].startswith("Written locally only — PUSH_ENABLED is off.")
    for provider, why in (
        ("mock", "the mock provider has no write side"),
        ("tfs", "PUSH_ENABLED is off"),  # a tracker provider since its iteration write
        ("gitlab", "PUSH_ENABLED is off"),  # a tracker provider since its write side
    ):
        monkeypatch.setattr(settings, "integration_provider", provider)
        monkeypatch.setattr(proposal_executor, "get_task_provider",
                            lambda: pytest.fail(f"{provider} must not be reached"))
        p = drafts_proposal()
        await proposal_executor.execute(p, "mahmoud", session(tasks()))
        assert p.execution_result["note"].startswith(f"Written locally only — {why}")
        assert "next sync restores the tracker's text" in p.execution_result["note"]


async def test_a_tracker_failure_keeps_the_local_write_and_names_the_row(github):
    github.fail = {"42"}
    p = drafts_proposal()
    await proposal_executor.execute(p, "mahmoud", session(tasks()))
    assert p.state == "executed"
    r = p.execution_result
    assert (r["written"], r["failed"]) == (["#42", "#8d"], ["#42: boom"]) and "pushed" not in r


async def test_a_bare_execute_without_a_session_writes_nothing():
    p = drafts_proposal()
    await proposal_executor.execute(p, "mahmoud", None)
    assert p.state == "approved" and "error" not in p.execution_result
    assert p.execution_result["written"] == []


async def test_nothing_written_keeps_the_proposal_approved(github):
    p = drafts_proposal([
        {"item": "#42", "task_id": "gone", "title": "T 42", "description": "D", "acceptance_criteria": ["a"]},
        {"item": "#43", "task_id": "t43", "title": "T 43", "description": "D3", "acceptance_criteria": []},
    ])
    await proposal_executor.execute(p, "mahmoud", session(tasks()))
    assert p.state == "approved"  # nothing was written, no receipt claims otherwise
    r = p.execution_result
    assert (r["written"], r["skipped"]) == ([], ["#42: not found", "#43: already has a description"])
    assert github.calls == [] and "note" not in r


# --- the providers: criteria ride the body on update --------------------------------


def test_github_carries_the_criteria_in_the_body():
    p = FakeGitHub([("PATCH", "/repos/acme/widgets/issues/42", gh_issue())])
    asyncio.run(p.update_task("42", ExternalTaskUpdate(description="D", acceptance_criteria="- a")))
    assert p.calls[0][3]["body"] == "D\n\n## Acceptance criteria\n- a"
    p = FakeGitHub([("PATCH", "/repos/acme/widgets/issues/42", gh_issue())])
    asyncio.run(p.update_task("42", ExternalTaskUpdate(acceptance_criteria="- a")))  # criteria alone
    assert "body" not in p.calls[0][3]


def test_jira_carries_the_criteria_in_the_description():
    read = ("GET", "/rest/api/3/issue/NW-42", 200, jira_issue())
    p = FakeJira([read, ("PUT", "/rest/api/3/issue/NW-42", 204, None), read])
    asyncio.run(p.update_task("NW-42", ExternalTaskUpdate(description="D", acceptance_criteria="- a")))
    doc = p.calls[1][2]["fields"]["description"]["content"]
    assert [para["content"][0]["text"] for para in doc] == ["D", "", "## Acceptance criteria", "- a"]
    p = FakeJira([read, read])
    asyncio.run(p.update_task("NW-42", ExternalTaskUpdate(acceptance_criteria="- a")))  # criteria alone
    assert all(m != "PUT" for m, _, _ in p.calls)


def test_linear_carries_the_criteria_in_the_description():
    p = FakeLinear([{"issues": {"nodes": [node()]}}, {"issueUpdate": {"success": True, "issue": node()}}])
    asyncio.run(p.update_task("ENG-42", ExternalTaskUpdate(description="D", acceptance_criteria="- a")))
    assert json.loads(p.queries[1][0])["input"] == {"description": "D\n\n## Acceptance criteria\n- a"}
    p = FakeLinear([{"issues": {"nodes": [node()]}}])
    asyncio.run(p.update_task("ENG-42", ExternalTaskUpdate(acceptance_criteria="- a")))  # criteria alone
    assert len(p.queries) == 1  # the read only; nothing sent


def test_tfs_carries_the_criteria_only_for_types_that_define_the_field():
    """The acceptance gate keys on the configured TFS_WORK_ITEM_TYPE, as every update does."""
    from test_tracker_moves import WORK_ITEM, tfs

    p, calls = tfs((200, WORK_ITEM), work_item_type="Bug")
    asyncio.run(
        p.update_task("4120", ExternalTaskUpdate(description="D", acceptance_criteria="- a"))
    )
    assert [(op["path"], op["value"]) for op in calls[0][2]] == [
        ("/fields/System.Description", "D"),
        ("/fields/Microsoft.VSTS.Common.AcceptanceCriteria", "- a"),
    ]
    p, calls = tfs((200, WORK_ITEM), work_item_type="Task")  # Task defines no such field
    asyncio.run(
        p.update_task("4120", ExternalTaskUpdate(description="D", acceptance_criteria="- a"))
    )
    assert [op["path"] for op in calls[0][2]] == ["/fields/System.Description"]


# --- the route ---------------------------------------------------------------------


def test_route_saves_the_report_and_maps_nothing_to_draft_to_409(monkeypatch):
    async def drafts(self, task_id=None):
        return {"proposal_id": "p1", "report": {"id": "REFINE-20261219"}}

    monkeypatch.setattr(AgentAnalysisService, "draft_acceptance_criteria", drafts)
    app.dependency_overrides[get_db] = override(object())
    try:
        r = TestClient(app).post("/api/v1/agent/analysis/acceptance_drafts")
        assert r.status_code == 200 and r.json() == {"proposal_id": "p1", "report": {"id": "REFINE-20261219"}}

        async def nothing(self, task_id=None):
            raise ValueError("No unrefined backlog items — every open item already has a description.")

        monkeypatch.setattr(AgentAnalysisService, "draft_acceptance_criteria", nothing)
        r = TestClient(app).post("/api/v1/agent/analysis/acceptance_drafts")
        assert r.status_code == 409 and r.json()["detail"].startswith("No unrefined backlog items")
    finally:
        app.dependency_overrides.clear()


def test_route_hands_task_id_over_and_maps_a_described_item_to_409(monkeypatch):
    seen = []

    async def drafts(self, task_id=None):
        seen.append(task_id)
        if task_id == "t-4130":
            raise ValueError("Task t-4130 is not an unrefined item — "
                             "it already has a description or is done.")

        return {"proposal_id": "p1"}

    monkeypatch.setattr(AgentAnalysisService, "draft_acceptance_criteria", drafts)
    app.dependency_overrides[get_db] = override(object())
    try:
        c = TestClient(app)
        url = "/api/v1/agent/analysis/acceptance_drafts"
        assert c.post(f"{url}?task_id=t-4131").status_code == 200
        r = c.post(f"{url}?task_id=t-4130")
        assert r.status_code == 409 and "not an unrefined item" in r.json()["detail"]
        assert c.post(url).status_code == 200  # the Backlog chip's call: no param
        assert seen == ["t-4131", "t-4130", None]
    finally:
        app.dependency_overrides.clear()


def test_drafts_text_is_one_block_per_item():
    assert _drafts_text([
        {"item": "#1", "title": "One", "description": "D1", "acceptance_criteria": ["a", "b"]},
        {"item": "#2", "title": "Two", "description": "D2", "acceptance_criteria": []},
    ]) == "#1 One\nD1\nAcceptance criteria:\n- a\n- b\n\n#2 Two\nD2"
