"""The delivery autopilot's control loop — ``AutopilotService``
(``app/services/autopilot_service.py``), the beat task (``autopilot_tasks.py``)
and the three ``/autopilot`` routes (``POST /tick`` queues the beat's own task,
its ``delay`` a recorder on the registered object) — had no test (issue #169).

No network, no DB, no broker. The service looks ``groq_json``,
``dispatch_coding_agent``, ``WebexClient`` and ``settings`` up as module
globals, so each is replaced ON THE MODULE; ``CodingRunService`` stays real
(``create_run`` is three lines over the fake session, its agent the mock).

Read order per tick — one row list per ``execute``, exhausted → no rows:
candidates → per dispatch the task's run (twice: the route's in-flight check,
then ``create_run``'s own) → approved proposals → per approved dispatch the
same pair → (task, member) rows, only with a bot token → stale blockers → one
dedupe read per blocker. ``db.get`` answers from ``docs`` by key: the dial,
the counters doc, a task or a sprint by id.
"""

import asyncio
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.api.v1 import autopilot as autopilot_api
from app.main import app
from app.database import get_db
from app.models.app_setting import AppSetting
from app.models.agent_run import AgentRun
from app.models.proposal import Proposal
from app.models.sprint import Sprint
from app.models.task import Task
from app.models.team import TeamMember
from app.services import autopilot_service as svc_mod
from app.services.autopilot_service import _EMPTY_COUNTERS, AutopilotService
from app.services.groq_client import GroqError
from app.tasks import autopilot_tasks
from test_sprint_lifecycle import _sql

TEAM_DAY = date(2031, 1, 2)  # never today: the ledger key must come from team_today()
KEY = f"autopilot:counters:{TEAM_DAY.isoformat()}"
SUITABLE = {"suitable": True, "confidence": "high", "reason": "small and specified"}


class _Sess:
    """One row list queued per ``execute``; ``get`` from ``docs`` by key; statements,
    adds, flushes and commits recorded; ``log`` interleaves commits with the
    queued delays. ``add`` numbers AgentRun / Proposal ids the way a flush would."""

    def __init__(self, reads=(), docs=None):
        self.stmts, self.adds, self.gets, self.log = [], [], [], []
        self.flushes = self.commits = 0
        self._reads = iter(reads)
        self.docs = dict(docs or {})

    async def execute(self, stmt):
        self.stmts.append(stmt)
        rows = next(self._reads, [])
        return SimpleNamespace(
            all=lambda: rows,
            scalars=lambda: SimpleNamespace(all=lambda: rows),
            first=lambda: rows[0] if rows else None,
            scalar_one_or_none=lambda: rows[0] if rows else None,
        )

    async def get(self, model, key):
        self.gets.append(key)
        return self.docs.get(key)

    def add(self, obj):
        if isinstance(obj, (AgentRun, Proposal)) and obj.id is None:
            obj.id = f"n{len(self.adds) + 1}"
        self.adds.append(obj)

    async def flush(self):
        self.flushes += 1

    async def commit(self):
        self.commits += 1
        self.log.append("commit")


def _rig(
    monkeypatch, *, mode="auto", limit=5, reads=(), docs=None, triages=(), token="", redirect=""
):
    """One recording session wired into the module; the clock's team day is TEAM_DAY."""
    session = _Sess(reads, docs)
    box = SimpleNamespace(delays=session.log, triaged=[], sent=[], fail_on=None)
    answers = iter(triages)

    async def fake_groq(prompt, system, feature=None):
        box.triaged.append(prompt)
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    class FakeWebex:
        def __init__(self, *args, **kwargs):
            pass

        async def send_to_email(self, email, text):
            box.sent.append((email, text))
            if email == box.fail_on:
                raise RuntimeError("boom")

    monkeypatch.setattr(svc_mod, "groq_json", fake_groq)
    monkeypatch.setattr(
        svc_mod,
        "dispatch_coding_agent",
        SimpleNamespace(delay=lambda run_id: session.log.append(f"delay:{run_id}")),
    )
    monkeypatch.setattr(svc_mod, "WebexClient", FakeWebex)
    monkeypatch.setattr(svc_mod, "team_today", lambda: TEAM_DAY)
    for name, value in (
        ("autopilot_default_mode", mode),
        ("autopilot_daily_limit", limit),
        ("autopilot_triage_per_tick", 3),
        ("autopilot_stale_task_days", 3),
        ("autopilot_blocker_escalation_days", 5),
        ("azure_repo_id", "cdn"),
        ("webex_bot_token", token),
        ("webex_redirect_to", redirect),
    ):
        monkeypatch.setattr(svc_mod.settings, name, value)
    return SimpleNamespace(session=session, box=box, svc=AutopilotService(session))


def _task(n="t1", **kw):
    kw.setdefault("title", f"Task {n}")
    return Task(id=n, status=kw.pop("status", "backlog"), **kw)


def _stale(n, **kw):
    """In progress, untouched for six days and a minute: `days_stuck` reads 6."""
    task = _task(n, status="in_progress", **kw)
    task.updated_at = datetime.now(timezone.utc) - timedelta(days=6, minutes=1)
    return task


def _member(email):
    return TeamMember(id=email, email=email, name="Dev")


def _saved(r, key):
    """The AppSetting rows the tick wrote, as (key, value)."""
    return [(s.key, s.value) for s in r.session.adds if isinstance(s, AppSetting)]


def _runs(r):
    return [a for a in r.session.adds if isinstance(a, AgentRun)]


def _proposals(r):
    return [a for a in r.session.adds if isinstance(a, Proposal)]


# ---- tick (1)-(3): candidates → triage → dispatch / propose / skip ----------


def test_auto_dispatches_a_suitable_task_and_commits_before_queueing_it(monkeypatch):
    task = _task()
    r = _rig(monkeypatch, reads=[[task], [], []], triages=[SUITABLE])
    out = asyncio.run(r.svc.tick())
    [run] = _runs(r)
    assert (run.task_id, run.status, run.error, run.repository) == ("t1", "dispatched", None, "cdn")
    assert task.autopilot_state == "dispatched"
    assert r.session.log == ["commit", f"delay:{run.id}"]  # durable before a worker hears of it
    assert out == {
        "mode": "auto",
        "budget_remaining": 4,
        "triaged": 1,
        "dispatched": 1,
        "suggested": 0,
        "skipped": 0,
        "nudged": 0,
        "escalated": 0,
    }
    assert _saved(r, KEY) == [(KEY, {**_EMPTY_COUNTERS, "triaged": 1, "dispatched": 1})]


def test_auto_stops_triaging_once_the_daily_budget_is_spent(monkeypatch):
    r = _rig(
        monkeypatch,
        limit=1,
        reads=[[_task("t1"), _task("t2")], [], []],
        triages=[SUITABLE, SUITABLE],
    )
    out = asyncio.run(r.svc.tick())
    assert len(r.box.triaged) == 1  # no Groq call for a dispatch we cannot make
    assert (out["triaged"], out["dispatched"], out["budget_remaining"]) == (1, 1, 0)


def test_auto_dispatches_up_to_the_limit_then_stops(monkeypatch):
    tasks = [_task(f"t{i}") for i in range(4)]
    r = _rig(monkeypatch, limit=3, reads=[tasks, [], [], [], [], [], []], triages=[SUITABLE] * 4)
    out = asyncio.run(r.svc.tick())
    assert (out["dispatched"], out["triaged"], len(_runs(r))) == (3, 3, 3)
    assert tasks[3].autopilot_state is None
    assert [x for x in r.session.log if x.startswith("delay:")] == [
        f"delay:{run.id}" for run in _runs(r)
    ]
    assert out["budget_remaining"] == 0


def test_an_exhausted_budget_skips_the_candidates_read_but_still_executes_approvals(monkeypatch):
    docs = {KEY: AppSetting(key=KEY, value={"dispatched": 5})}
    proposal = Proposal(
        id="p1", type="autopilot_dispatch", state="approved", content={"task_id": "t9"}
    )
    docs["t9"] = _task("t9")
    r = _rig(monkeypatch, docs=docs, reads=[[proposal], [], []])
    out = asyncio.run(r.svc.tick())
    assert r.box.triaged == [] and "autopilot_state IS NULL" not in " ".join(
        map(_sql, r.session.stmts)
    )
    assert (proposal.state, out["dispatched"], out["budget_remaining"]) == (
        "executed",
        6,
        0,
    )  # a human said yes
    assert len([x for x in r.session.log if x.startswith("delay:")]) == 1


@pytest.mark.parametrize(
    "triage, reason",
    [
        (
            {"suitable": False, "confidence": "high", "reason": "needs a product decision"},
            "needs a product decision",
        ),
        ({"suitable": True, "confidence": "low"}, "confidence=low"),
    ],
)
def test_an_unsuitable_or_low_confidence_task_is_skipped_with_its_reason(
    monkeypatch, triage, reason
):
    task = _task()
    r = _rig(monkeypatch, reads=[[task]], triages=[triage])
    out = asyncio.run(r.svc.tick())
    assert task.autopilot_state == "skipped" and _runs(r) == [] and r.box.delays == []
    assert _saved(r, KEY)[0][1]["skips"] == [
        {"task_id": "t1", "title": "Task t1", "reason": reason}
    ]
    assert (out["triaged"], out["skipped"], out["dispatched"]) == (1, 1, 0)


def test_the_skip_audit_keeps_the_last_twenty(monkeypatch):
    tasks = [_task(f"t{i}") for i in range(23)]
    vague = {"suitable": False, "confidence": "high", "reason": "vague"}
    r = _rig(monkeypatch, reads=[tasks], triages=[vague] * 23)
    asyncio.run(r.svc.tick())
    skips = _saved(r, KEY)[0][1]["skips"]
    assert [s["task_id"] for s in skips] == [f"t{i}" for i in range(3, 23)]


def test_a_triage_failure_stops_the_batch_and_leaves_that_task_untouched(monkeypatch):
    t1, t2, t3 = _task("t1"), _task("t2"), _task("t3")
    r = _rig(monkeypatch, reads=[[t1, t2, t3], [], []], triages=[SUITABLE, GroqError("down")])
    out = asyncio.run(r.svc.tick())
    assert (out["triaged"], out["dispatched"], len(r.box.triaged)) == (1, 1, 2)
    assert (
        t2.autopilot_state is None and t3.autopilot_state is None
    )  # not "skipped": the next tick retries both


@pytest.mark.parametrize(
    "triage, reasoning, confidence",
    [
        (SUITABLE, "small and specified", "high"),
        (
            {"suitable": True, "confidence": "medium"},
            "Autopilot triage: suitable for the coding agent.",
            "medium",
        ),
    ],
)
def test_propose_mode_queues_a_proposal_and_never_dispatches(
    monkeypatch, triage, reasoning, confidence
):
    task = _task()
    r = _rig(monkeypatch, mode="propose", limit=0, reads=[[task]], triages=[triage])
    out = asyncio.run(r.svc.tick())  # limit 0: proposing costs no dispatch budget
    [p] = _proposals(r)
    assert (p.type, p.state, p.created_by_agent, p.reasoning, p.confidence) == (
        "autopilot_dispatch",
        "pending_review",
        "autopilot",
        reasoning,
        confidence,
    )
    assert p.content == {
        "task_id": "t1",
        "task_title": "Task t1",
        "repository": "cdn",
        "triage": triage,
    }
    assert task.autopilot_state == "suggested"
    assert r.session.commits == 0 and r.box.delays == []  # the caller owns the commit
    assert (out["suggested"], out["dispatched"]) == (1, 0)


# ---- tick (4): approved autopilot_dispatch proposals -----------------------


def _approved(task_id="t1", **content):
    return Proposal(
        id="p1",
        type="autopilot_dispatch",
        state="approved",
        content={"task_id": task_id, **content},
    )


def test_an_approved_proposal_dispatches_on_the_next_tick_flipped_in_the_same_commit(monkeypatch):
    proposal, task = _approved(repository="repo-2"), _task()
    r = _rig(monkeypatch, docs={"t1": task}, reads=[[], [proposal], [], []])
    asyncio.run(r.svc.tick())
    [run] = _runs(r)
    assert (proposal.state, proposal.execution_result) == ("executed", {"run_id": run.id})
    assert (run.repository, task.autopilot_state) == ("repo-2", "dispatched")
    assert r.session.log == ["commit", f"delay:{run.id}"]


@pytest.mark.parametrize("status", ["running", "pr_open", "merged"])
def test_an_approved_proposal_whose_task_already_has_a_live_run_is_handed_back(monkeypatch, status):
    """The route returns an in-flight run untouched (coding.py's dispatch); a manual
    dispatch between propose and approve must not be reset and queued a second time."""
    live = AgentRun(id="live-1", task_id="t1", status=status)
    proposal, task = _approved(), _task()
    r = _rig(monkeypatch, docs={"t1": task}, reads=[[], [proposal], [live]])
    out = asyncio.run(r.svc.tick())
    assert (proposal.state, task.autopilot_state) == ("executed", "dispatched")
    assert proposal.execution_result == {"run_id": "live-1", "note": f"already {status}"}
    assert (live.status, r.session.log, r.session.commits) == (status, [], 0)
    assert (out["dispatched"], _runs(r)) == (0, [])


@pytest.mark.parametrize("status", ["failed", "ci_failed"])
def test_an_approved_proposal_retries_a_dead_run_in_place_like_the_route(monkeypatch, status):
    live = AgentRun(id="live-1", task_id="t1", status=status, error="boom")
    proposal, task = _approved(), _task()
    r = _rig(monkeypatch, docs={"t1": task}, reads=[[], [proposal], [live], [live]])
    out = asyncio.run(r.svc.tick())
    assert (live.status, live.error, proposal.execution_result) == (
        "dispatched",
        None,
        {"run_id": "live-1"},
    )
    assert r.session.log == ["commit", "delay:live-1"] and out["dispatched"] == 1


def test_an_approved_proposal_for_a_missing_task_fails_without_dispatching(monkeypatch):
    proposal = _approved(task_id="gone")
    r = _rig(monkeypatch, reads=[[], [proposal]])
    asyncio.run(r.svc.tick())
    assert (proposal.state, proposal.execution_result) == (
        "failed",
        {"error": "Task not found: gone"},
    )
    assert r.session.log == [] and r.session.commits == 0


@pytest.mark.parametrize("status", ["done", "in_progress", "review"])
def test_an_approved_proposal_for_a_task_that_moved_on_is_retired_not_run(monkeypatch, status):
    """Approved days ago; a human finished, started or sent the item to review
    meanwhile — the candidate set the proposal was born from no longer holds it."""
    task = _task(status=status)
    proposal = _approved()
    r = _rig(monkeypatch, docs={"t1": task}, reads=[[], [proposal], []])
    out = asyncio.run(r.svc.tick())
    assert (proposal.state, proposal.execution_result) == (
        "failed",
        {"error": f"Task is {status} — not dispatched"},
    )
    assert (_runs(r), r.session.log, out["dispatched"]) == ([], [], 0)
    assert task.autopilot_state is None  # never "dispatched"
    assert len(r.session.stmts) == 3  # candidates, approved, the blocker sweep: no run lookup


@pytest.mark.parametrize("status", ["backlog", "todo"])
def test_an_approved_proposal_still_dispatches_a_task_in_the_candidates_set(monkeypatch, status):
    task = _task(status=status)
    proposal = _approved()
    r = _rig(monkeypatch, docs={"t1": task}, reads=[[], [proposal], [], []])
    out = asyncio.run(r.svc.tick())
    [run] = _runs(r)
    assert (proposal.state, proposal.execution_result) == ("executed", {"run_id": run.id})
    assert task.autopilot_state == "dispatched" and r.session.log == ["commit", f"delay:{run.id}"]
    assert out["dispatched"] == 1


# ---- tick (5): stale-task nudges -------------------------------------------


def test_no_bot_token_means_no_nudge_read_and_no_send(monkeypatch):
    r = _rig(monkeypatch, token="")
    out = asyncio.run(r.svc.tick())
    assert "team_members" not in " ".join(map(_sql, r.session.stmts))
    assert (r.box.sent, out["nudged"]) == ([], 0)


def test_nudges_reach_real_addresses_only_and_stamp_after_a_successful_send(monkeypatch):
    ok, flaky, synth = _stale("a"), _stale("b"), _stale("c")
    rows = [
        (ok, _member("dev@acme.io")),
        (flaky, _member("flaky@acme.io")),
        (synth, _member("x@delivery.local")),
    ]
    r = _rig(monkeypatch, token="tok", reads=[[], [], rows])
    r.box.fail_on = "flaky@acme.io"
    out = asyncio.run(r.svc.tick())
    assert [e for e, _ in r.box.sent] == ["dev@acme.io", "flaky@acme.io"]
    assert "'Task a' has had no update for 6 days" in r.box.sent[0][1]
    assert ok.autopilot_nudged_at is not None  # the 24h guard's stamp
    assert flaky.autopilot_nudged_at is None and synth.autopilot_nudged_at is None
    assert out["nudged"] == 1


def test_test_mode_sends_no_nudges_they_would_all_land_on_the_tester(monkeypatch):
    task = _stale("a")
    r = _rig(
        monkeypatch,
        token="tok",
        redirect="tester@acme.io",
        reads=[[], [], [(task, _member("dev@acme.io"))]],
    )
    out = asyncio.run(r.svc.tick())
    assert (r.box.sent, task.autopilot_nudged_at, out["nudged"]) == ([], None, 0)


def test_the_nudge_query_pins_status_age_and_the_24h_guard(monkeypatch):
    r = _rig(monkeypatch, token="tok")
    asyncio.run(r.svc.tick())
    sql = next(s for s in map(_sql, r.session.stmts) if "team_members" in s)
    assert "tasks.status = 'in_progress'" in sql and "tasks.updated_at <" in sql
    assert "tasks.autopilot_nudged_at IS NULL OR tasks.autopilot_nudged_at <" in sql
    assert "JOIN team_members ON tasks.assignee_id = team_members.id" in sql


# ---- tick (6): blocker escalations -----------------------------------------


def test_stale_blockers_escalate_once_per_task_scoped_to_their_sprint_or_portfolio(monkeypatch):
    with_sprint, loose = _stale("a", sprint_id="s1"), _stale("b")
    docs = {"s1": Sprint(id="s1", stream_id="st1", name="Sprint")}
    r = _rig(monkeypatch, docs=docs, reads=[[], [], [with_sprint, loose], [], ["p-old"]])
    out = asyncio.run(r.svc.tick())
    [p] = _proposals(r)
    assert (
        p.type,
        p.state,
        p.escalated,
        p.scope,
        p.stream_id,
        p.confidence,
        p.created_by_agent,
    ) == (
        "stale_blocker",
        "pending_review",
        True,
        "stream",
        "st1",
        "high",
        "autopilot",
    )
    assert p.content == {"task_id": "a", "task_title": "Task a", "days_stuck": 6}
    assert (
        p.reasoning == "'Task a' has been in progress for 6 days with no update — likely blocked."
    )
    assert (out["escalated"], r.session.gets.count("s1")) == (1, 1)


def test_the_dedupe_read_pins_type_open_states_and_the_task(monkeypatch):
    r = _rig(monkeypatch, reads=[[], [], [_stale("a")], []])
    asyncio.run(r.svc.tick())
    sql = next(s for s in map(_sql, r.session.stmts) if "stale_blocker" in s)
    assert "proposals.type = 'stale_blocker'" in sql
    assert "proposals.state IN ('pending_review', 'approved')" in sql
    assert "(proposals.content ->> 'task_id') = 'a'" in sql


# ---- the candidates read, the dial, the ledger -----------------------------


def test_the_candidates_read_pins_open_untriaged_run_less_tasks_oldest_first(monkeypatch):
    r = _rig(monkeypatch)
    asyncio.run(r.svc.tick())
    sql = _sql(r.session.stmts[0])
    assert "tasks.status IN ('backlog', 'todo')" in sql and "tasks.autopilot_state IS NULL" in sql
    assert (
        "agent_runs.id IS NULL" in sql and "ORDER BY tasks.created_at" in sql and "LIMIT 3" in sql
    )


def test_the_ledger_is_read_and_written_under_the_team_s_day(monkeypatch):
    docs = {KEY: AppSetting(key=KEY, value={"triaged": 4})}
    r = _rig(monkeypatch, docs=docs)
    asyncio.run(r.svc.tick())
    assert r.session.gets[:2] == ["autopilot", KEY]  # 2031-01-02: never the container's date
    assert docs[KEY].value == {
        **_EMPTY_COUNTERS,
        "triaged": 4,
    }  # rewritten in place under the same key


def test_status_merges_the_stored_dial_over_the_env_and_clamps_the_budget(monkeypatch):
    docs = {
        "autopilot": AppSetting(key="autopilot", value={"mode": "propose", "daily_limit": 2}),
        KEY: AppSetting(key=KEY, value={"dispatched": 5, "skips": None}),
    }
    r = _rig(monkeypatch, docs=docs)
    status = asyncio.run(r.svc.get_status())
    assert (
        status["mode"],
        status["daily_limit"],
        status["repository"],
        status["budget_remaining"],
    ) == (
        "propose",
        2,
        "cdn",
        0,
    )
    assert (status["stale_task_days"], status["blocker_escalation_days"]) == (3, 5)
    assert status["today"] == {**_EMPTY_COUNTERS, "dispatched": 5}


def test_update_state_merges_the_patch_in_place_or_adds_the_row(monkeypatch):
    stored = AppSetting(key="autopilot", value={"mode": "auto"})
    r = _rig(monkeypatch, docs={"autopilot": stored})
    out = asyncio.run(r.svc.update_state({"daily_limit": 3}))
    assert out == {  # the PUT's answer is the full dial: env defaults under the stored doc
        "mode": "auto",
        "daily_limit": 3,
        "repository": "cdn",
        "stale_task_days": 3,
        "blocker_escalation_days": 5,
    }
    assert stored.value == {"mode": "auto", "daily_limit": 3} and stored.updated_at is not None
    assert r.session.adds == [] and r.session.flushes == 1
    r2 = _rig(monkeypatch)
    asyncio.run(r2.svc.update_state({"mode": "off"}))
    assert [(s.key, s.value) for s in r2.session.adds] == [("autopilot", {"mode": "off"})]


# ---- the beat task and the two routes --------------------------------------


def _beat(monkeypatch, mode):
    session = _Sess(docs={"autopilot": AppSetting(key="autopilot", value={"mode": mode})})

    @asynccontextmanager
    async def _cm():
        yield session

    monkeypatch.setattr(autopilot_tasks, "create_task_session", _cm)
    return session


def test_the_beat_task_short_circuits_when_the_dial_is_off(monkeypatch):
    session = _beat(monkeypatch, "off")

    async def _no_tick(self):
        raise AssertionError("tick ran while off")

    monkeypatch.setattr(AutopilotService, "tick", _no_tick)
    assert asyncio.run(autopilot_tasks._tick()) == {"skipped": "autopilot is off"}
    assert autopilot_tasks.autopilot_tick() == {
        "skipped": "autopilot is off"
    }  # the registered task, inline
    assert session.commits == 0


def test_the_beat_task_commits_what_the_tick_wrote(monkeypatch):
    session = _beat(monkeypatch, "auto")

    async def _tick(self):
        return {"mode": "auto"}

    monkeypatch.setattr(AutopilotService, "tick", _tick)
    assert asyncio.run(autopilot_tasks._tick()) == {"mode": "auto"}
    assert session.commits == 1


class _Api:
    def __init__(self):
        self.calls = []
        self.state = {"mode": "auto"}
        self.status = {"mode": "auto", "daily_limit": 5, "today": {}, "budget_remaining": 5}

    async def get_state(self):
        return self.state

    async def get_status(self):
        return self.status

    async def update_state(self, patch):
        self.calls.append(patch)
        return self.status


def _call(monkeypatch, api, method, body=None, path="/api/v1/autopilot"):
    session = _Sess()

    async def _override():
        yield session

    monkeypatch.setattr(autopilot_api, "AutopilotService", lambda db: api)
    app.dependency_overrides[get_db] = _override
    try:
        return TestClient(app).request(method, path, json=body), session
    finally:
        app.dependency_overrides.clear()


def _queued(monkeypatch):
    """``autopilot_tick.delay`` becomes a recorder on the registered task object."""
    calls = []
    monkeypatch.setattr(autopilot_api.autopilot_tick, "delay", lambda: calls.append(1))
    return calls


def test_the_routes_share_the_status_shape_and_the_put_sends_only_what_was_set(monkeypatch):
    api = _Api()
    res, session = _call(monkeypatch, api, "GET")
    assert res.status_code == 200 and res.json() == api.status and session.commits == 0
    body = {
        "mode": "propose",
        "daily_limit": 0,
        "repository": None,
    }  # the card's clear-repository send
    res, session = _call(monkeypatch, api, "PUT", body)
    assert res.status_code == 200 and res.json() == api.status and session.commits == 1
    assert api.calls == [body]  # an explicit null reaches the service; unset keys never do


@pytest.mark.parametrize("body", [{"mode": "sideways"}, {"daily_limit": 51}, {"daily_limit": -1}])
def test_the_put_refuses_a_bad_mode_or_limit_before_the_service(monkeypatch, body):
    api = _Api()
    res, session = _call(monkeypatch, api, "PUT", body)
    assert res.status_code == 422 and api.calls == [] and session.commits == 0


@pytest.mark.parametrize("mode", ["propose", "auto"])
def test_run_tick_now_queues_one_pass_and_answers_202(monkeypatch, mode):
    api = _Api()
    api.state = {"mode": mode}
    queued = _queued(monkeypatch)
    res, session = _call(monkeypatch, api, "POST", path="/api/v1/autopilot/tick")
    assert res.status_code == 202 and res.json() == {"status": "tick_scheduled"}
    assert queued == [1]  # the beat's own task — every guard the tick has applies
    assert session.commits == 0 and api.calls == []  # reads the dial, writes nothing


def test_run_tick_now_is_a_409_while_the_dial_is_off(monkeypatch):
    api = _Api()
    api.state = {"mode": "off"}
    queued = _queued(monkeypatch)
    res, session = _call(monkeypatch, api, "POST", path="/api/v1/autopilot/tick")
    assert res.status_code == 409
    assert res.json()["detail"] == "Autopilot is off — pick Propose or Auto first"
    assert queued == [] and session.commits == 0  # the beat task would only skip it


def test_run_tick_now_reads_the_dial_not_the_status(monkeypatch):
    api = _Api()

    async def _no(self):
        raise AssertionError("the press must not pay the counters read")

    monkeypatch.setattr(_Api, "get_status", _no)
    queued = _queued(monkeypatch)
    res, _ = _call(monkeypatch, api, "POST", path="/api/v1/autopilot/tick")
    assert res.status_code == 202 and queued == [1]
