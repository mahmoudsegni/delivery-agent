"""Pure tests for the decision queue's coding_pr sentence (issue #160), the
run / title joins the queue, the brief and the chat echo share (issue #166)
and the recovery cut's row label (issue #211).

No network, no DB: ``_summary`` runs on detached ``Proposal`` / ``AgentRun`` rows
built by hand, and the cases through ``linked_runs`` / ``task_titles`` and the
real ``decision_items`` feed a session that answers its reads from a queue
(pending, approved-open, runs, titles — in that order).
"""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

from sqlalchemy.dialects import postgresql

from app.api.v1.exec import (
    DecisionItem,
    _summary,
    _task_id,
    decision_items,
    linked_runs,
    task_titles,
)
from app.integrations.commands import _decision_row
from app.models.agent_run import AgentRun
from app.models.proposal import Proposal

_NOW = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
GRADED = [
    {"text": "Endpoint behaves as described", "met": True, "note": ""},
    {"text": "Tests added/updated", "met": True, "note": ""},
    {"text": "CI green", "met": None, "note": "only the pipeline can show it"},
]
VERDICT = " — spec check: 2 of 3 criteria met"


def _pr(state="pending_review", id="p1"):
    # scope / escalated set by hand: their column defaults apply at flush only,
    # and DecisionItem refuses the None a detached row carries.
    return Proposal(id=id, type="coding_pr", state=state, scope="project", escalated=False)


def _run(result, id="r1", **kw):
    return AgentRun(id=id, task_id="t1", status="pr_open", result=result, **kw)


def test_coding_pr_sentence_carries_the_spec_check_count():
    run = _run({"criteria": GRADED})
    assert _summary(_pr(), run, "CDN PoC") == f"Review the AI pull request for 'CDN PoC'{VERDICT}"
    assert _summary(_pr("approved"), run, "CDN PoC") == (
        f"Merge the approved AI pull request for 'CDN PoC'{VERDICT}"
    )


def test_ungraded_check_shows_the_note_then_nothing():
    note = "Spec check unavailable (GROQ_API_KEY not configured)."
    bare = "Review the AI pull request for 'CDN'"
    ungraded = _run({"criteria": [], "spec_check_note": note})
    assert _summary(_pr(), ungraded, "CDN") == f"{bare} — {note}"
    assert _summary(_pr(), _run(None), "CDN") == bare  # a run from before #159
    assert _summary(_pr(), None, "CDN") == bare  # the CSV export and the brief


def test_only_a_true_met_counts():
    rows = [{"met": True}, {"met": None}, {"met": False}, {}]
    sentence = _summary(_pr(), _run({"criteria": rows}), "CDN")
    assert sentence.endswith(" — spec check: 1 of 4 criteria met")


class _Sess:
    """Answers ``execute`` from a queue, one list per read — proposals, runs, (id, title) rows."""

    def __init__(self, *reads):
        self.reads = list(reads)
        self.stmts = []

    async def execute(self, stmt):
        self.stmts.append(stmt)
        rows = self.reads.pop(0)

        def all_():
            return rows

        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=all_), all=all_)


def _sql(stmt) -> str:
    return str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


async def test_linked_runs_is_one_statement_or_none():
    run = _run({"criteria": GRADED}, proposal_id="p1")
    db = _Sess([run])
    assert await linked_runs(db, [_pr()]) == {"p1": run}
    assert "agent_runs.proposal_id IN ('p1')" in _sql(db.stmts[0])
    assert await linked_runs(db, []) == {}  # nothing to look up → no statement
    assert db.reads == [] and len(db.stmts) == 1


async def test_task_titles_follows_the_content_then_the_run():
    run = _run({"criteria": GRADED}, proposal_id="p1")  # task_id "t1"
    with_content = _pr()
    with_content.content = {"task_id": "t9"}
    assert _task_id(with_content, run) == "t9"
    assert _task_id(_pr(), run) == "t1"
    assert _task_id(_pr(), None) is None
    db = _Sess([("t9", "Content wins")])
    assert await task_titles(db, [with_content], {"p1": run}) == {"t9": "Content wins"}
    assert "tasks.id IN ('t9')" in _sql(db.stmts[0])
    assert await task_titles(db, [_pr()], {}) == {}  # nothing to look up → no statement
    assert db.reads == [] and len(db.stmts) == 1


def test_decision_items_hands_the_linked_run_to_the_sentence():
    skipped = "Spec check skipped: the model graded 2 of 3 criteria."
    runs = [
        _run(
            {"criteria": GRADED},
            proposal_id="p1",
            pr_url="https://github.com/acme/widgets/pull/492",
        ),
        _run({"criteria": [], "spec_check_note": skipped}, id="r2", proposal_id="p2"),
    ]
    db = _Sess([_pr()], [_pr("approved", id="p2")], runs, [("t1", "CDN PoC")])
    items = asyncio.run(decision_items(db))
    assert [i.summary for i in items] == [
        f"Review the AI pull request for 'CDN PoC'{VERDICT}",
        f"Merge the approved AI pull request for 'CDN PoC' — {skipped}",
    ]
    assert (items[0].run_id, items[0].run_status, items[0].pr_url) == (
        "r1",
        "pr_open",
        "https://github.com/acme/widgets/pull/492",
    )


def test_chat_row_keeps_the_verdict_on_a_long_title():
    title = (
        "POC for CDN suggested solution — origin shield, per-region fallback tables and its tests"
    )
    summary = _summary(_pr(), _run({"criteria": GRADED}), title)
    assert len(summary) == 155  # the old 120 cut showed the title alone and dropped the verdict
    item = DecisionItem(
        id="p1",
        type="coding_pr",
        state="pending_review",
        scope="project",
        escalated=False,
        summary=summary,
        created_at=_NOW,
    )
    assert _decision_row(item, _NOW) == f"PR {summary} · 0h #p1"


# ---- the recovery cut's row label (issue: #209's cut) --------------------------------------


def _cut_row(agent):
    item = DecisionItem(
        id="p1",
        type="scope_cut",
        state="pending_review",
        scope="project",
        escalated=False,
        summary="Defer #4124 and #4122 to fit the forecast",
        created_by_agent=agent,
        created_at=_NOW,
    )
    return _decision_row(item, _NOW)


def test_a_risk_watch_scope_cut_reads_as_a_recovery_cut_in_the_queue():
    assert (
        _cut_row("risk-watch") == "Recovery cut Defer #4124 and #4122 to fit the forecast · 0h #p1"
    )
    # The creep watchdog's own draft and a Sprint-page draft keep the type label.
    assert _cut_row("scope-watch") == "Scope cut Defer #4124 and #4122 to fit the forecast · 0h #p1"
    assert _cut_row(None) == "Scope cut Defer #4124 and #4122 to fit the forecast · 0h #p1"


def test_decision_items_carries_the_drafting_agent_into_the_chat_row():
    cut = Proposal(
        id="c1",
        type="scope_cut",
        state="pending_review",
        scope="project",
        escalated=False,
        created_by_agent="risk-watch",
    )
    cut.content = {"sprint_id": "s1", "defer": ["#4124"]}
    items = asyncio.run(decision_items(_Sess([cut], [], [])))  # no task_id → no titles read
    assert [i.created_by_agent for i in items] == ["risk-watch"]
    assert _decision_row(items[0], _NOW).startswith("Recovery cut ")
