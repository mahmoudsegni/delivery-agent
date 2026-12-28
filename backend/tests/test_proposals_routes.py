"""Pure tests for the proposals routes (issue #192): the approve / reject
wrappers around ``proposal_executor.apply_decision`` (the 404 / 400 mapping, the
``X-User-Name`` reviewer rule, one live-update event per decision and none on a
failure) and the list / get / create routes (state filter, order, bounded
limit, the response shape).

No network, no DB: ``apply_decision`` and ``publish_event`` are replaced on the
route module and each read route's one statement is answered by a recording
fake session. Four cases go through ``TestClient`` because the behaviour is
FastAPI's own — a required body, a bounded query, the parsed UUID path key.
"""

import uuid
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException

from app.api.v1 import agent as agent_api
from app.models.proposal import Proposal
from test_sprint_edit import _call
from test_sprint_lifecycle import _sql

ID = uuid.uuid4()
BASE = "/api/v1/agent/proposals"


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return self._rows

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None


class Session:
    """Every execute is answered with these rows; records statements, adds, commits."""

    def __init__(self, *rows):
        self._result = _Result(list(rows))
        self.stmts = []
        self.adds = []
        self.commits = 0

    async def execute(self, stmt):
        self.stmts.append(stmt)
        return self._result

    def add(self, obj):
        obj.id = obj.id or str(ID)  # what a flush does
        self.adds.append(obj)

    async def commit(self):
        self.commits += 1

    async def refresh(self, obj):
        pass


def _proposal(state="executed", **kw):
    return Proposal(
        id=str(ID), type="sprint_planning", state=state, content={"sprint": "2412"}, **kw
    )


def _wire(monkeypatch, result=None, raises=None):
    """Replaces apply_decision and publish_event as the route reads them; records both."""
    calls, published = [], []
    result = result if result is not None else _proposal()

    async def fake_apply(db, proposal_id, *, approve, reason, reviewer):
        calls.append((proposal_id, approve, reason, reviewer))
        if raises:
            raise raises
        return result

    async def fake_publish(message):
        published.append(message)

    monkeypatch.setattr(agent_api.proposal_executor, "apply_decision", fake_apply)
    monkeypatch.setattr(agent_api, "publish_event", fake_publish)
    return calls, published


# Approve / reject — the wrapper's contract with the executor.


async def test_approve_returns_the_decision_and_publishes_the_invalidation(monkeypatch):
    calls, published = _wire(monkeypatch, _proposal("executed"))
    res = await agent_api.approve_proposal(ID, None, x_user_name="Sarah%20Chen", db=Session())
    assert calls == [(ID, True, None, "Sarah Chen")]
    assert published == [agent_api._DECISION_INVALIDATION]
    assert res.state == "executed"  # whatever execute left it as, not a hard-coded "approved"


async def test_approve_passes_its_reason_and_the_decoded_reviewer(monkeypatch):
    calls, _ = _wire(monkeypatch)
    await agent_api.approve_proposal(
        ID,
        agent_api.ApproveRejectRequest(reason="plan holds"),
        x_user_name="  Sarah%20Chen ",
        db=Session(),
    )
    assert calls == [(ID, True, "plan holds", "Sarah Chen")]


def test_reviewer_name_decodes_defaults_and_caps():
    reviewer = agent_api._reviewer
    assert reviewer(None) == "unknown"
    assert reviewer("  %20 ") == "unknown"
    assert reviewer("Jos%C3%A9%20Garc%C3%ADa") == "José García"
    assert reviewer("x" * 150) == "x" * 100


async def test_approve_unknown_id_is_404_and_publishes_nothing(monkeypatch):
    _, published = _wire(monkeypatch, raises=LookupError(ID))
    with pytest.raises(HTTPException) as exc:
        await agent_api.approve_proposal(ID, None, x_user_name=None, db=Session())
    assert exc.value.status_code == 404
    assert exc.value.detail == f"Proposal not found: {ID}"
    assert published == []


async def test_approve_on_a_decided_proposal_is_400_naming_the_state(monkeypatch):
    _, published = _wire(monkeypatch, raises=ValueError("approved"))
    with pytest.raises(HTTPException) as exc:
        await agent_api.approve_proposal(ID, None, x_user_name="Sarah", db=Session())
    assert exc.value.status_code == 400
    assert (
        exc.value.detail == "Cannot approve proposal in state: approved. Expected: pending_review"
    )
    assert published == []


async def test_reject_passes_the_reason_and_publishes(monkeypatch):
    calls, published = _wire(monkeypatch, _proposal("rejected"))
    res = await agent_api.reject_proposal(
        ID,
        agent_api.ApproveRejectRequest(reason="duplicate of #4122"),
        x_user_name="Sarah",
        db=Session(),
    )
    assert calls == [(ID, False, "duplicate of #4122", "Sarah")]
    assert published == [agent_api._DECISION_INVALIDATION]
    assert res.state == "rejected"


async def test_reject_maps_the_same_two_errors(monkeypatch):
    cases = [
        (LookupError(ID), 404, f"Proposal not found: {ID}"),
        (
            ValueError("rejected"),
            400,
            "Cannot reject proposal in state: rejected. Expected: pending_review",
        ),
    ]
    for raises, code, detail in cases:
        _, published = _wire(monkeypatch, raises=raises)
        with pytest.raises(HTTPException) as exc:
            await agent_api.reject_proposal(
                ID, agent_api.ApproveRejectRequest(reason="x"), x_user_name=None, db=Session()
            )
        assert exc.value.status_code == code
        assert exc.value.detail == detail
        assert published == []


# List / get / create — one statement each, the response shape in between.


async def test_list_filters_by_state_newest_first_within_the_limit():
    db = Session(_proposal("approved", reviewed_by="Sarah"), _proposal("approved"))
    rows = await agent_api.list_proposals(state="approved", limit=5, db=db)
    sql = _sql(db.stmts[0])
    assert "WHERE proposals.state = 'approved'" in sql
    assert "ORDER BY proposals.created_at DESC" in sql
    assert sql.endswith("LIMIT 5")
    assert [r.state for r in rows] == ["approved", "approved"]
    assert rows[0].reviewed_by == "Sarah"


async def test_list_without_a_state_has_no_where_clause():
    db = Session()
    assert await agent_api.list_proposals(state=None, limit=50, db=db) == []
    sql = _sql(db.stmts[0])
    assert " WHERE " not in sql
    assert sql.endswith("LIMIT 50")


async def test_get_maps_the_row_and_404s_an_unknown_id():
    reviewed_at = datetime(2026, 12, 28, 3, tzinfo=timezone.utc)
    p = _proposal("approved", reviewed_by="Sarah Chen", reviewed_at=reviewed_at)
    res = await agent_api.get_proposal(p.id, db=Session(p))
    assert res.id == str(p.id)
    assert (res.state, res.reviewed_by, res.reviewed_at) == ("approved", "Sarah Chen", reviewed_at)
    assert res.content == {"sprint": "2412"}
    with pytest.raises(HTTPException) as exc:
        await agent_api.get_proposal(ID, db=Session())
    assert (exc.value.status_code, exc.value.detail) == (404, f"Proposal not found: {ID}")


async def test_create_starts_pending_review_attributed_to_the_frontend_by_default():
    db = Session()
    res = await agent_api.create_proposal(
        agent_api.CreateProposalRequest(type="sprint_planning", content={"sprint": "2412"}), db=db
    )
    assert len(db.adds) == 1 and db.commits == 1
    assert (db.adds[0].state, db.adds[0].created_by_agent) == ("pending_review", "frontend-agent")
    assert res.id == str(ID)


async def test_create_keeps_the_agent_the_caller_names():
    db = Session()
    await agent_api.create_proposal(
        agent_api.CreateProposalRequest(type="blocker_detection", created_by_agent="groq"), db=db
    )
    assert db.adds[0].created_by_agent == "groq"


# Through FastAPI: the body rule, the UUID path key, the bounded limit.


def test_reject_requires_a_body_and_approve_does_not(monkeypatch):
    calls, published = _wire(monkeypatch)
    db = Session()
    assert _call(db, "POST", f"{BASE}/{ID}/reject").status_code == 422
    assert calls == []
    res = _call(db, "POST", f"{BASE}/{ID}/approve", headers={"X-User-Name": "Sarah%20Chen"})
    assert res.status_code == 200
    assert res.json()["state"] == "executed"
    assert calls == [(ID, True, None, "Sarah Chen")]  # ID, not its string: FastAPI parsed the key
    assert len(published) == 1


def test_a_non_uuid_key_is_422_before_any_lookup(monkeypatch):
    calls, _ = _wire(monkeypatch)
    db = Session()
    assert _call(db, "GET", f"{BASE}/junk").status_code == 422
    assert _call(db, "POST", f"{BASE}/junk/reject", json={"reason": "x"}).status_code == 422
    assert calls == []


def test_limit_is_bounded_and_the_default_is_50():
    for bad in (-1, 0, 501):
        assert _call(Session(), "GET", f"{BASE}?limit={bad}").status_code == 422
    for query, limit in (("?limit=500", 500), ("", 50)):
        db = Session()
        assert _call(db, "GET", f"{BASE}{query}").status_code == 200
        assert _sql(db.stmts[0]).endswith(f"LIMIT {limit}")
