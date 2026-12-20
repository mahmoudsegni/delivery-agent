"""Guardrails and gates of the coding-agent PR loop — CodingRunService (issue #158).

The one module every AgentRun transition goes through, and the README's
"guardrails" promise, had no test of its own. No network, no DB: a recording
session, a fake agent returning the one result each case is about (the
MockCodingAgent for the happy paths), and ``RunEventRecorder.emit`` no-op'd —
it opens its own DB session, and the timeline is not what these cases pin.
Diffs are written by hand so each guardrail sees exactly the shape it judges.
"""

import re
from uuid import uuid4

import pytest

from app.config import settings
from app.integrations.coding_agent import (
    AgentRunResult,
    AgentSpec,
    CIStatus,
    CodingAgentError,
    GuardrailViolation,
    MergeResult,
)
from app.models.agent_run import AgentRun
from app.models.proposal import Proposal
from app.models.task import Task
from app.services.coding_run_service import CodingRunService, _diff_paths, pr_proposal_for
from app.services.run_event_service import RunEventRecorder

SPEC = AgentSpec(task_id="t-1", summary="Implement: hold-status flag", target_dirs=["backend/app"])
DIFF = (
    "diff --git a/backend/app/feature.py b/backend/app/feature.py\n"
    "+++ b/backend/app/feature.py\n@@ -0,0 +1,2 @@\n+def feature():\n+    return True\n"
    "diff --git a/backend/app/tests/test_feature.py b/backend/app/tests/test_feature.py\n"
    "+++ b/backend/app/tests/test_feature.py\n@@ -0,0 +1,1 @@\n+def test_feature(): pass\n"
)


class _Result:
    def __init__(self, one=None):
        self._one = one

    def scalar_one_or_none(self):
        return self._one


class _Session:
    """Answers the queued selects in order; records adds and commits."""

    def __init__(self, *answers):
        self.answers = [_Result(one=a) for a in answers]
        self.added, self.commits, self.stmts = [], 0, []

    async def execute(self, stmt):
        self.stmts.append(stmt)
        return self.answers.pop(0)

    def add(self, obj):
        obj.id = obj.id or str(uuid4())  # the mixin's id default, applied by the real flush
        self.added.append(obj)

    async def flush(self):
        pass

    async def commit(self):
        self.commits += 1


class _Agent:
    """Stand-in adapter: hands back fixed results, remembers the calls."""

    event_sink = None  # so _attach_recorder's hasattr branch has something to set

    def __init__(self, run=None, ci=None, merge=None):
        self._run, self._ci, self._merge = run, ci, merge
        self.calls = []

    async def run(self, spec, branch, repo=None):
        self.calls.append(("run", branch))
        return self._run

    async def revise(self, spec, prev, comment, repo=None):
        self.calls.append(("revise", comment, prev.pr_id))
        return self._run

    async def get_ci_status(self, pr_id, branch, poll_count=0, repo=None):
        self.calls.append(("ci", poll_count))
        return self._ci

    async def merge(self, pr_id, repo=None):
        self.calls.append(("merge", pr_id))
        return self._merge


async def _no_emit(self, *args, **kwargs):
    pass


@pytest.fixture
def svc(monkeypatch):
    monkeypatch.setattr(settings, "coding_agent_provider", "mock")
    monkeypatch.setattr(settings, "coding_agent_allowed_dirs", "backend/app")
    monkeypatch.setattr(settings, "require_tests", True)
    monkeypatch.setattr(settings, "coding_agent_max_diff_lines", 800)
    monkeypatch.setattr(settings, "coding_agent_cost_ceiling", 5.0)
    monkeypatch.setattr(settings, "coding_agent_max_iterations", 3)
    monkeypatch.setattr(settings, "coding_agent_max_ci_polls", 2)
    monkeypatch.setattr(RunEventRecorder, "emit", _no_emit)
    return CodingRunService(_Session())


def _result(**over):
    base = {
        "branch_name": "agent/t-1", "diff": DIFF, "diff_lines": 3,
        "pr_id": "PR-1", "pr_url": "u", "cost": 1.0,
    }
    return AgentRunResult(**{**base, **over})


def _run(**over):
    # Column defaults apply at flush: a detached run carries None otherwise.
    base = {
        "id": "r-1", "task_id": "t-1", "status": "dispatched",
        "cost_estimate": 0.0, "iteration": 0, "ci_poll_count": 0,
    }
    return AgentRun(**{**base, **over})


# ---- diff guardrails -------------------------------------------------------


def test_diff_paths_reads_the_new_side_only():
    assert _diff_paths(DIFF) == ["backend/app/feature.py", "backend/app/tests/test_feature.py"]
    assert _diff_paths("") == []


def test_a_compliant_diff_passes(svc):
    svc._enforce_diff_guardrails(_result())


@pytest.mark.parametrize(
    ("over", "message"),
    [
        ({"diff": "", "diff_lines": 0}, "Agent produced an empty diff."),
        ({"empty": True}, "Agent produced an empty diff."),
        ({"diff_lines": 801}, "Diff too large: 801 > 800 lines."),
        (
            {"diff": DIFF.replace("backend/app/", "web/src/")},
            "disallowed paths: ['web/src/feature.py'",
        ),
        (
            {"diff": DIFF[: DIFF.index("diff --git a/backend/app/tests")], "diff_lines": 2},
            "diff touches no test files",
        ),
    ],
)
def test_each_breach_names_itself(svc, over, message):
    with pytest.raises(GuardrailViolation, match=re.escape(message)):
        svc._enforce_diff_guardrails(_result(**over))


def test_an_empty_allowlist_and_require_tests_off_let_the_same_diff_through(svc, monkeypatch):
    outside = _result(diff=DIFF.replace("backend/app/", "web/src/"))
    no_tests = _result(diff=DIFF[: DIFF.index("diff --git a/backend/app/tests")], diff_lines=2)
    monkeypatch.setattr(settings, "coding_agent_allowed_dirs", " ,")
    svc._enforce_diff_guardrails(outside)
    monkeypatch.setattr(settings, "require_tests", False)
    svc._enforce_diff_guardrails(no_tests)


# ---- do_run ----------------------------------------------------------------


async def test_do_run_publishes_running_before_the_agent_runs(svc):
    session = svc.db
    svc.agent = _Agent(run=_result())

    async def run(spec, branch, repo=None):
        raise GuardrailViolation("stop here")

    svc.agent.run = run
    with pytest.raises(GuardrailViolation):
        await svc.do_run(_run(), SPEC)
    assert session.commits == 1  # the "running" transition is committed first
    assert session.stmts == []  # do_run reads nothing


async def test_do_run_records_the_result_and_hands_over_to_ci(svc):
    svc.agent = _Agent(run=_result(summary="Adds the flag"))
    run = _run(ci_poll_count=7)
    result = await svc.do_run(run, SPEC)
    assert svc.agent.calls == [("run", "agent/t-1")]
    assert run.result == result.model_dump()
    assert (run.branch_name, run.pr_id, run.pr_url) == ("agent/t-1", "PR-1", "u")
    assert (run.status, run.cost_estimate, run.ci_poll_count) == ("ci_pending", 1.0, 0)


async def test_do_run_stops_at_the_cost_ceiling(svc):
    svc.agent = _Agent(run=_result(cost=5.5))
    run = _run()
    with pytest.raises(GuardrailViolation, match="Cost ceiling exceeded: 5.5 > 5.0"):
        await svc.do_run(run, SPEC)
    assert run.status == "running" and run.result is None


async def test_do_run_passes_at_exactly_the_ceiling(svc):
    svc.agent = _Agent(run=_result(cost=5.0))
    run = _run()
    await svc.do_run(run, SPEC)
    assert run.status == "ci_pending" and run.cost_estimate == 5.0


async def test_the_mock_agent_result_passes_its_own_guardrails(svc):
    run = _run()
    await svc.do_run(run, SPEC)
    assert run.status == "ci_pending" and run.pr_id.startswith("MOCK-PR-")


# ---- do_revise ---------------------------------------------------------------


async def test_revise_refuses_past_the_iteration_cap(svc):
    svc.agent = _Agent(run=_result())
    with pytest.raises(GuardrailViolation, match="Iteration cap reached"):
        await svc.do_revise(_run(status="pr_open", iteration=3), "again")
    assert svc.agent.calls == []


async def test_revise_refuses_at_exactly_the_ceiling(svc):
    svc.agent = _Agent(run=_result())
    with pytest.raises(GuardrailViolation, match="Cost ceiling reached before revise"):
        await svc.do_revise(_run(status="pr_open", cost_estimate=5.0), "again")
    assert svc.agent.calls == []


async def test_run_and_revise_both_enforce_the_diff_guardrails(svc):
    svc.agent = _Agent(run=_result(diff="", diff_lines=0))
    with pytest.raises(GuardrailViolation, match="empty diff"):
        await svc.do_run(_run(), SPEC)
    with pytest.raises(GuardrailViolation, match="empty diff"):
        await svc.do_revise(_run(status="pr_open", spec=SPEC.model_dump()), "again")


async def test_revise_updates_the_same_pr_and_counts_the_round(svc):
    svc.agent = _Agent(run=_result(summary="Revised"))
    run = _run(status="pr_open", spec=SPEC.model_dump(), pr_id="PR-1", ci_poll_count=7)
    run.result = {"branch_name": "agent/t-1", "pr_id": "PR-1"}
    await svc.do_revise(run, "add the missing test")
    assert svc.agent.calls == [("revise", "add the missing test", "PR-1")]
    assert (run.status, run.iteration, run.ci_poll_count) == ("ci_pending", 1, 0)
    assert (run.last_review_comment, run.result["summary"]) == ("add the missing test", "Revised")
    assert svc.db.commits == 1  # "running" is published before the long revision


# ---- CI gate -----------------------------------------------------------------


async def test_green_ci_opens_the_proposal(svc):
    svc.agent = _Agent(ci=CIStatus(state="success"))
    run = _run(
        status="ci_pending", result={"diff": DIFF, "summary": "s"}, spec=SPEC.model_dump(),
        pr_id="PR-1", pr_url="u",
    )
    assert await svc.do_poll_ci(run) == "success"
    assert run.status == "pr_open"
    [proposal] = svc.db.added
    assert isinstance(proposal, Proposal) and run.proposal_id is proposal.id
    assert (proposal.type, proposal.state) == ("coding_pr", "pending_review")
    assert proposal.reasoning == "Implement: hold-status flag"
    assert (proposal.content["run_id"], proposal.content["pr_url"]) == ("r-1", "u")


async def test_red_ci_fails_the_run_without_a_proposal(svc):
    svc.agent = _Agent(ci=CIStatus(state="failed"))
    run = _run(status="ci_pending")
    assert await svc.do_poll_ci(run) == "failed"
    assert (run.status, run.error) == ("ci_failed", "CI failed")
    assert svc.db.added == []


async def test_pending_ci_polls_again_until_the_budget_runs_out(svc):
    svc.agent = _Agent(ci=CIStatus(state="pending"))
    run = _run(status="ci_pending")
    assert await svc.do_poll_ci(run) == "running"
    assert run.ci_poll_count == 1 and run.status == "ci_pending"
    assert await svc.do_poll_ci(run) == "failed"
    assert (run.status, run.error) == ("ci_failed", "CI did not complete within the poll budget.")


async def test_register_proposal_refreshes_the_existing_one(svc):
    existing = Proposal(type="coding_pr", state="approved", content={}, reasoning="old")
    svc.db = _Session(existing)
    run = _run(
        status="ci_pending", proposal_id="p-1", result={"summary": "s"}, spec=SPEC.model_dump()
    )
    proposal = await svc.register_proposal(run)
    assert proposal is existing and existing.state == "pending_review"
    assert existing.reasoning == SPEC.summary
    assert existing.content["spec"] == SPEC.model_dump()
    assert svc.db.added == []


def test_pr_proposal_for_a_bare_run_reads_a_default_reasoning():
    # no spec, no result: the guards hold and the queue still gets a sentence
    fresh = pr_proposal_for(_run())
    assert (fresh.reasoning, fresh.content["task_id"]) == ("Coding-agent pull request.", "t-1")


# ---- merge -------------------------------------------------------------------


async def test_merge_needs_pr_open(svc):
    svc.agent = _Agent(merge=MergeResult(merged=True))
    with pytest.raises(CodingAgentError, match="Cannot merge run in status ci_pending"):
        await svc.do_merge(_run(status="ci_pending"))
    assert svc.agent.calls == []


async def test_merge_needs_an_approved_proposal(svc):
    svc.agent = _Agent(merge=MergeResult(merged=True))
    svc.db = _Session(Proposal(type="coding_pr", state="pending_review"), None)
    with pytest.raises(CodingAgentError, match="Proposal must be approved before merge"):
        await svc.do_merge(_run(status="pr_open", proposal_id="p-1"))  # still in review
    with pytest.raises(CodingAgentError, match="Proposal must be approved before merge"):
        await svc.do_merge(_run(status="pr_open", proposal_id="ghost"))  # no such row
    assert svc.agent.calls == []


async def test_a_failed_merge_is_loud(svc):
    svc.agent = _Agent(merge=MergeResult(merged=False, reason="conflicts"))
    with pytest.raises(CodingAgentError, match="Merge failed: conflicts"):
        await svc.do_merge(_run(status="pr_open"))
    assert svc.agent.calls == [("merge", "")]


async def test_merge_closes_the_task_and_logs_the_transition(svc):
    svc.agent = _Agent(merge=MergeResult(merged=True, commit_id="c1"))
    task = Task(id="t-1", title="Hold flag", status="review", sprint_id=None)
    svc.db = _Session(Proposal(type="coding_pr", state="approved"), task)
    run = _run(status="pr_open", proposal_id="p-1", pr_id="PR-1")
    await svc.do_merge(run)
    assert run.status == "merged" and svc.agent.calls == [("merge", "PR-1")]
    assert task.status == "done"
    [event] = svc.db.added
    assert (event.from_status, event.to_status, event.source) == ("review", "done", "agent")


async def test_merging_an_already_done_task_logs_no_second_transition(svc):
    svc.agent = _Agent(merge=MergeResult(merged=True))
    svc.db = _Session(Task(id="t-1", title="Hold flag", status="done", sprint_id=None))
    await svc.do_merge(_run(status="pr_open"))
    assert svc.db.added == []
