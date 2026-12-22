"""The coding-agent Celery glue — ``_dispatch`` / ``_poll`` / ``_revise`` / ``_merge`` / ``_poll_inflight``
and the five registered tasks in ``app/tasks/coding_tasks.py`` (issue #165).

No network, no DB, no broker, nothing under ``app/`` touched. The glue looks
``create_task_session``, ``CodingRunService`` and ``poll_coding_ci`` up as
module globals at call time, so the first two are replaced ON THE MODULE and
the task object's two queue methods (``delay`` / ``apply_async``) become
recorders on the OBJECT — the registered tasks are called inline (Celery runs
the body eagerly and touches neither broker nor backend), so the task object
itself must stay real. #158 pinned the service, #162 the routes; this pins
what runs between them in production: the fail path, the merge rollback, the
requeue countdown and the beat's in-flight sweep.
"""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from app.models.agent_run import AgentRun
from app.tasks import coding_tasks
from test_sprint_lifecycle import _sql


class _Session:
    """Commits / rollbacks counted, statements captured, one row list queued per execute."""

    def __init__(self, reads=()):
        self.commits = self.rollbacks = 0
        self.stmts = []
        self._reads = iter(reads)

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1

    async def execute(self, stmt):
        self.stmts.append(stmt)
        return SimpleNamespace(all=lambda: next(self._reads))


class _Service:
    """Every method the glue calls; ``fail_at`` names the one that raises,
    ``park`` makes do_run / do_revise leave the status alone."""

    def __init__(self, run, *, suitable=True, outcome="green", fail_at=None, park=False):
        self.run, self.suitable, self.outcome = run, suitable, outcome
        self.fail_at, self.park = fail_at, park
        self.calls, self.fails = [], []

    def _step(self, name):
        self.calls.append(name)
        if self.fail_at == name:
            raise RuntimeError("boom")

    async def get_run(self, run_id):
        self._step("get_run")
        return self.run

    async def get_task(self, run):
        self._step("get_task")

    async def do_groom(self, run, task):
        self._step("do_groom")

    async def do_triage(self, run, task, spec):
        self._step("do_triage")
        return SimpleNamespace(suitable=self.suitable)

    async def do_run(self, run, spec):
        self._step("do_run")
        if not self.park:
            run.status = "ci_pending"

    async def do_poll_ci(self, run):
        self._step("do_poll_ci")
        run.status = {"green": "pr_open", "red": "ci_failed"}.get(self.outcome, run.status)
        return self.outcome

    async def do_revise(self, run, comment):
        self._step("do_revise")
        if not self.park:
            run.status = "ci_pending"

    async def do_merge(self, run):
        self._step("do_merge")
        run.status = "merged"

    async def fail(self, run, reason):
        self.fails.append(reason)
        run.status = "failed"


def _rig(monkeypatch, status="dispatched", reads=(), **svc_kw):
    """One run, one recording session, one fake service — wired into the module."""
    session = _Session(reads)
    run = AgentRun(id="run-1", task_id="t1", status=status)
    svc = _Service(run, **svc_kw)
    box = SimpleNamespace(delays=[], applied=[])

    @asynccontextmanager
    async def _cm():
        yield session

    monkeypatch.setattr(coding_tasks, "create_task_session", _cm)
    monkeypatch.setattr(coding_tasks, "CodingRunService", lambda _: svc)
    monkeypatch.setattr(coding_tasks.poll_coding_ci, "delay", lambda *a: box.delays.append(a))
    monkeypatch.setattr(
        coding_tasks.poll_coding_ci, "apply_async", lambda *a, **kw: box.applied.append((a, kw))
    )
    monkeypatch.setattr(coding_tasks.settings, "coding_agent_ci_poll_interval", 37)
    return SimpleNamespace(session=session, svc=svc, box=box, run=run)


FAILED = {"run_id": "run-1", "status": "failed", "error": "boom"}


# _dispatch


def test_dispatch_stops_at_an_unsuitable_task_without_polling(monkeypatch):
    r = _rig(monkeypatch, suitable=False)
    assert asyncio.run(coding_tasks._dispatch("run-1")) == {
        "run_id": "run-1",
        "status": "dispatched",
    }
    assert r.svc.calls == ["get_run", "get_task", "do_groom", "do_triage"]  # never do_run
    assert (r.session.commits, r.session.rollbacks, r.box.delays, r.box.applied) == (1, 0, [], [])


def test_dispatch_queues_the_first_ci_poll_once_ci_is_pending(monkeypatch):
    r = _rig(monkeypatch)
    assert asyncio.run(coding_tasks._dispatch("run-1")) == {
        "run_id": "run-1",
        "status": "ci_pending",
    }
    assert (r.box.delays, r.box.applied, r.session.commits, r.session.rollbacks) == (
        [("run-1",)],
        [],
        1,
        0,
    )


def test_dispatch_failure_marks_the_run_failed_and_polls_nothing(monkeypatch):
    r = _rig(monkeypatch, fail_at="do_run")
    assert asyncio.run(coding_tasks._dispatch("run-1")) == FAILED
    assert r.svc.fails == ["boom"] and r.run.status == "failed"
    # the failed return is inside the block, so the requeue after it is never reached
    assert (r.session.commits, r.session.rollbacks, r.box.delays, r.box.applied) == (1, 0, [], [])


# _poll


def test_poll_leaves_a_run_that_is_no_longer_pending_alone(monkeypatch):
    r = _rig(monkeypatch, status="pr_open")
    assert asyncio.run(coding_tasks._poll("run-1")) == {"run_id": "run-1", "status": "pr_open"}
    assert r.svc.calls == ["get_run"]  # no CI read, nothing to commit
    assert (r.session.commits, r.box.applied) == (0, [])


def test_poll_requeues_with_the_configured_countdown_while_ci_runs(monkeypatch):
    r = _rig(monkeypatch, status="ci_pending", outcome="running")
    assert asyncio.run(coding_tasks._poll("run-1")) == {"run_id": "run-1", "status": "ci_pending"}
    # 37 is the value the rig set on settings.coding_agent_ci_poll_interval
    assert r.box.applied == [((), {"args": ["run-1"], "countdown": 37})]
    assert r.box.delays == [] and r.session.commits == 1


@pytest.mark.parametrize(("outcome", "status"), [("green", "pr_open"), ("red", "ci_failed")])
def test_poll_does_not_requeue_once_ci_answers(monkeypatch, outcome, status):
    r = _rig(monkeypatch, status="ci_pending", outcome=outcome)
    assert asyncio.run(coding_tasks._poll("run-1")) == {"run_id": "run-1", "status": status}
    assert (r.box.applied, r.box.delays, r.session.commits) == ([], [], 1)


def test_poll_failure_marks_the_run_failed_without_requeue(monkeypatch):
    r = _rig(monkeypatch, status="ci_pending", fail_at="do_poll_ci")
    assert asyncio.run(coding_tasks._poll("run-1")) == FAILED
    assert r.svc.fails == ["boom"]
    assert (r.box.applied, r.box.delays, r.session.commits) == ([], [], 1)


# _revise


def test_revise_requeues_the_poll_once_the_revision_is_pending(monkeypatch):
    r = _rig(monkeypatch, status="pr_open")
    assert asyncio.run(coding_tasks._revise("run-1", "add tests")) == {
        "run_id": "run-1",
        "status": "ci_pending",
    }
    assert r.svc.calls == ["get_run", "do_revise"]
    assert (r.box.delays, r.session.commits, r.session.rollbacks) == ([("run-1",)], 1, 0)


def test_revise_failure_marks_the_run_failed_and_polls_nothing(monkeypatch):
    r = _rig(monkeypatch, fail_at="do_revise")
    assert asyncio.run(coding_tasks._revise("run-1", "add tests")) == FAILED
    assert r.svc.fails == ["boom"]
    assert (r.box.delays, r.session.commits) == ([], 1)


# _merge — the one path that must NOT fail the run


def test_merge_failure_rolls_back_and_keeps_the_pr_reviewable(monkeypatch):
    r = _rig(monkeypatch, status="pr_open", fail_at="do_merge")
    assert asyncio.run(coding_tasks._merge("run-1")) == {
        "run_id": "run-1",
        "status": "pr_open",
        "error": "boom",
    }
    assert r.svc.fails == [] and r.run.status == "pr_open"
    assert (r.session.commits, r.session.rollbacks) == (0, 1)


def test_merge_success_commits_the_new_status(monkeypatch):
    r = _rig(monkeypatch, status="pr_open")
    assert asyncio.run(coding_tasks._merge("run-1")) == {"run_id": "run-1", "status": "merged"}
    assert (r.session.commits, r.session.rollbacks) == (1, 0)


# The glue reads the status, it never assumes


@pytest.mark.parametrize(
    ("helper", "args", "step"),
    [("_dispatch", ("run-1",), "do_run"), ("_revise", ("run-1", "add tests"), "do_revise")],
)
def test_dispatch_and_revise_poll_only_when_the_run_says_ci_is_pending(
    monkeypatch, helper, args, step
):
    r = _rig(monkeypatch, park=True)
    assert asyncio.run(getattr(coding_tasks, helper)(*args)) == {
        "run_id": "run-1",
        "status": "dispatched",
    }
    assert r.svc.calls[-1] == step
    assert r.box.delays == [] and r.box.applied == []


# The beat sweep


def test_inflight_sweep_queues_one_poll_per_pending_run(monkeypatch):
    r = _rig(monkeypatch, reads=[[("r1",), ("r2",)]])  # rows are 1-tuples: select(AgentRun.id)
    assert asyncio.run(coding_tasks._poll_inflight()) == {"enqueued": 2}
    assert r.box.delays == [("r1",), ("r2",)]
    assert "WHERE agent_runs.status = 'ci_pending'" in _sql(r.session.stmts[0])


def test_inflight_sweep_with_nothing_pending_queues_nothing(monkeypatch):
    r = _rig(monkeypatch, reads=[[]])
    assert asyncio.run(coding_tasks._poll_inflight()) == {"enqueued": 0}
    assert r.box.delays == []


# The registered tasks


def test_the_registered_tasks_run_their_helpers_inline(monkeypatch):
    r = _rig(monkeypatch, status="pr_open", reads=[[("r1",)]])
    assert coding_tasks.dispatch_coding_agent("run-1") == {
        "run_id": "run-1",
        "status": "ci_pending",
    }
    assert coding_tasks.revise_coding_run("run-1", "add tests") == {
        "run_id": "run-1",
        "status": "ci_pending",
    }
    assert coding_tasks.poll_coding_ci("run-1") == {"run_id": "run-1", "status": "pr_open"}  # green
    assert coding_tasks.merge_coding_run("run-1") == {"run_id": "run-1", "status": "merged"}
    assert coding_tasks.poll_inflight_coding_ci() == {"enqueued": 1}
    assert r.box.delays == [("run-1",), ("run-1",), ("r1",)]


def test_dispatch_and_revise_carry_the_backstop_time_limits():
    """dispatch / revise carry the backstop; the rest inherit the app's LLM default."""
    for task in (coding_tasks.dispatch_coding_agent, coding_tasks.revise_coding_run):
        assert (task.soft_time_limit, task.time_limit) == (1800, 2100)
    for task in (
        coding_tasks.poll_coding_ci,
        coding_tasks.merge_coding_run,
        coding_tasks.poll_inflight_coding_ci,
    ):
        assert (task.soft_time_limit, task.time_limit) == (300, 360)
