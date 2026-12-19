"""Spec check on a coding run — CodingRunService._check_spec (issue #159).

No network, no DB. ``do_run`` / ``do_revise`` grade the diff against
``spec.acceptance`` through ``groq_json``: the demo replays a canned answer,
every other shape is faked by patching ``coding_run_service.groq_json`` (the
name the service imported). ``RunEventRecorder.emit`` opens its own DB session
and is replaced by a no-op — the timeline is not what these cases pin.
"""

import pytest

from app.config import settings
from app.integrations.coding_agent import AgentRunResult, AgentSpec
from app.models.agent_run import AgentRun
from app.services import coding_run_service as crs
from app.services.coding_run_service import CodingRunService
from app.services.groq_client import GroqError
from app.services.run_event_service import RunEventRecorder

SPEC = AgentSpec(
    task_id="t-1",
    summary="Implement: hold-status flag",
    acceptance=["the flag is persisted", "tests cover it", "CI green"],
)


class _Session:
    def __init__(self):
        self.added, self.commits = [], 0

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        self.commits += 1

    async def flush(self):
        pass

    async def execute(self, stmt):
        raise AssertionError("do_run / do_revise / register_proposal read nothing here")


async def _no_emit(self, *args, **kwargs):
    pass


@pytest.fixture
def svc(monkeypatch):
    monkeypatch.setattr(settings, "demo_mode", True)
    monkeypatch.setattr(settings, "coding_agent_provider", "mock")
    monkeypatch.setattr(RunEventRecorder, "emit", _no_emit)
    return CodingRunService(_Session())


def _run():
    # Column defaults apply at flush: a detached run carries None otherwise.
    return AgentRun(
        id="r-1", task_id="t-1", status="dispatched",
        cost_estimate=0.0, iteration=0, ci_poll_count=0,
    )


async def test_do_run_grades_each_criterion_in_order(svc):
    run = _run()
    result = await svc.do_run(run, SPEC)
    rows = run.result["criteria"]
    assert [r["text"] for r in rows] == SPEC.acceptance
    assert all(r["met"] in (True, False, None) and r["note"] for r in rows)
    assert any(r["met"] is None for r in rows)  # "CI green" is not in a diff
    assert result.criteria == rows and run.result["spec_check_note"] is None
    assert run.status == "ci_pending"


async def test_revise_regrades_the_new_diff(svc):
    run = _run()
    run.status, run.iteration, run.spec = "pr_open", 1, SPEC.model_dump()
    run.result = {
        "branch_name": "agent/t-1",
        "criteria": [{"text": "stale", "met": True, "note": ""}],
        "spec_check_note": "stale",
    }
    await svc.do_revise(run, "add the missing test")
    assert [r["text"] for r in run.result["criteria"]] == SPEC.acceptance
    assert run.result["spec_check_note"] is None


async def test_the_prompt_carries_the_criteria_and_the_diff(svc, monkeypatch):
    seen = {}

    async def record(prompt, system, **kwargs):
        seen.update(prompt=prompt, system=system, kwargs=kwargs)
        return {"criteria": [{"met": True}]}

    monkeypatch.setattr(crs, "groq_json", record)
    await svc.do_run(_run(), SPEC)
    assert "1. the flag is persisted\n2. tests cover it\n3. CI green" in seen["prompt"]
    assert "test_feature_" in seen["prompt"] and "Diff:\n" in seen["prompt"]
    assert "meets each acceptance criterion" in seen["system"]
    assert seen["kwargs"] == {"feature": "spec_check"}


async def test_an_unavailable_model_never_fails_the_run(svc, monkeypatch):
    async def down(*args, **kwargs):
        raise GroqError("GROQ_API_KEY not configured")

    monkeypatch.setattr(crs, "groq_json", down)
    run = _run()
    await svc.do_run(run, SPEC)
    assert run.status == "ci_pending"
    assert run.result["criteria"] == []
    assert "Spec check unavailable (GROQ_API_KEY not configured)" in run.result["spec_check_note"]


async def test_an_off_shape_answer_is_skipped_with_a_note(svc, monkeypatch):
    for answer, graded in (
        ({"criteria": [{"met": True}]}, "1"),
        ({"criteria": [{"met": True}, "not a row", {"met": False}]}, "2"),
        ({"criteria": "yes"}, "0"),
        ({}, "0"),
    ):
        async def odd(*args, _answer=answer, **kwargs):
            return _answer

        monkeypatch.setattr(crs, "groq_json", odd)
        run = _run()
        await svc.do_run(run, SPEC)
        assert run.status == "ci_pending"
        assert run.result["criteria"] == []
        assert run.result["spec_check_note"] == f"Spec check skipped: the model graded {graded} of 3 criteria."


async def test_a_non_bool_met_reads_as_unverifiable(svc, monkeypatch):
    async def odd(*args, **kwargs):
        return {"criteria": [{"met": "yes", "note": None}, {"met": 1}, {"met": None, "note": "pipeline"}]}

    monkeypatch.setattr(crs, "groq_json", odd)
    run = _run()
    await svc.do_run(run, SPEC)
    assert [r["met"] for r in run.result["criteria"]] == [None, None, None]
    assert [r["note"] for r in run.result["criteria"]] == ["", "", "pipeline"]


async def test_nothing_to_grade_makes_no_call(svc, monkeypatch):
    async def never(*args, **kwargs):
        raise AssertionError("called with nothing to grade")

    monkeypatch.setattr(crs, "groq_json", never)
    await svc._check_spec(SPEC.model_copy(update={"acceptance": []}), AgentRunResult(branch_name="b", diff="+x"))
    await svc._check_spec(SPEC, AgentRunResult(branch_name="b"))


async def test_the_proposal_carries_the_check(svc, monkeypatch):
    run = _run()
    await svc.do_run(run, SPEC)
    proposal = await svc.register_proposal(run)
    assert proposal.content["criteria"] == run.result["criteria"]
    assert proposal.content["spec_check_note"] is None

    async def down(*args, **kwargs):
        raise GroqError("GROQ_API_KEY not configured")

    monkeypatch.setattr(crs, "groq_json", down)
    run = _run()
    await svc.do_run(run, SPEC)
    proposal = await svc.register_proposal(run)
    assert proposal.content["criteria"] == [] == run.result["criteria"]
    assert proposal.content["spec_check_note"] == run.result["spec_check_note"]
