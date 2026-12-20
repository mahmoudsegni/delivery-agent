"""Pure tests for the seed --if-empty guard (issue #75).

Same philosophy as test_github_provider: no network, no DB — swap the session
maker for one yielding a recording fake and assert the contract the compose
`init` service depends on: --if-empty never wipes a populated DB, while an
empty DB (or a plain run) still wipes and re-inserts.
"""

import asyncio
from contextlib import asynccontextmanager

import app.seed as seed_mod
from app.models.agent_run import AgentRun
from app.models.proposal import Proposal
from app.models.task import Task
from app.services.coding_run_service import pr_proposal_for

WIPES = 12  # delete() statements seed() issues before inserting anything


class _FakeSession:
    """Records execute() calls; scalar() always returns `count`."""

    def __init__(self, count: int) -> None:
        self.count = count
        self.executed = 0
        self.added: list[object] = []  # every add()ed / add_all()ed object, in order
        self._ids = 0

    async def execute(self, stmt):
        self.executed += 1

    async def scalar(self, stmt):
        return self.count

    async def flush(self):
        # The Python-side id defaults (BaseMixin) the real flush applies.
        for obj in self.added:
            if isinstance(obj, (AgentRun, Proposal)) and obj.id is None:
                self._ids += 1
                obj.id = f"seed-{self._ids}"

    async def commit(self):
        pass

    def add(self, obj):
        self.added.append(obj)

    def add_all(self, objs):
        self.added.extend(objs)


def _patch_maker(monkeypatch, count: int) -> _FakeSession:
    session = _FakeSession(count)

    @asynccontextmanager
    async def maker():
        yield session

    monkeypatch.setattr(seed_mod, "async_session_maker", maker)
    return session


def test_if_empty_skips_populated_db(monkeypatch):
    session = _patch_maker(monkeypatch, count=7)
    asyncio.run(seed_mod.seed(if_empty=True))
    assert session.executed == 0  # nothing wiped


def test_if_empty_seeds_empty_db(monkeypatch):
    session = _patch_maker(monkeypatch, count=0)
    asyncio.run(seed_mod.seed(if_empty=True))
    assert session.executed == WIPES


def test_plain_run_always_resets(monkeypatch):
    session = _patch_maker(monkeypatch, count=7)
    asyncio.run(seed_mod.seed())
    assert session.executed == WIPES


def test_demo_tasks_carry_descriptions_except_the_three_unrefined(monkeypatch):
    # /groom's "unrefined" (issue #143) needs a mixed backlog: exactly three items stay
    # blank, and they must be open ones — /groom lists only non-done items.
    session = _patch_maker(monkeypatch, count=0)
    asyncio.run(seed_mod.seed())
    tasks = {t.external_id or "": t for t in session.added if isinstance(t, Task)}
    assert len(tasks) == len(seed_mod.TASKS)
    blank = sorted(ref for ref, t in tasks.items() if not (t.description or "").strip())
    assert blank == ["4108", "4110", "4121"]
    assert all(tasks[ref].status != "done" for ref in blank)


def test_unplanned_demo_items_are_all_in_a_sprint():
    # The scope-creep chip only counts sprint items, so the demo's mid-flight
    # items must live in one of the two seeded sprints.
    assert set(seed_mod.UNPLANNED_IDS) <= seed_mod.MESSAGING_IDS | seed_mod.CALENDAR_IDS


def test_demo_queue_opens_with_a_coding_pr_proposal(monkeypatch):
    # The pr_open CDN run gets the pending coding_pr a green CI poll would open —
    # built by the service's own pr_proposal_for, so the card and the decision
    # queue read the same shape a real run writes.
    session = _patch_maker(monkeypatch, count=0)
    asyncio.run(seed_mod.seed())
    runs = [r for r in session.added if isinstance(r, AgentRun)]
    (open_run,) = [r for r in runs if r.status == "pr_open"]
    (proposal,) = [p for p in session.added if isinstance(p, Proposal) and p.type == "coding_pr"]
    c = proposal.content
    assert (proposal.state, proposal.created_by_agent) == ("pending_review", "coding-agent")
    assert open_run.proposal_id == proposal.id and proposal.id is not None
    assert pr_proposal_for(open_run).content == c
    assert (c["run_id"], c["diff_summary"], c["diff"]) == (
        open_run.id,
        open_run.result["summary"],
        open_run.result["diff"],
    )
    assert (c["pr_url"], c["branch"]) == (open_run.pr_url, open_run.branch_name)
    assert proposal.reasoning == open_run.spec["summary"]
    assert [g["met"] for g in c["criteria"]] == [True, True, None]
    assert c["spec_check_note"] is None  # a graded check carries no note
    assert [g["text"] for g in c["criteria"]] == open_run.spec["acceptance"]
    assert c["diff_lines"] == sum(
        1
        for ln in open_run.result["diff"].splitlines()
        if ln.startswith("+") and not ln.startswith("+++")
    )
    # the merged and running demo runs stay plain: no spec, no result, no proposal
    assert all(r.proposal_id is None for r in runs if r is not open_run)
