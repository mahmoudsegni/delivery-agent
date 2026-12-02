"""Pure tests for editing a pending proposal before approval (issue #69).

No network, no DB: the route's single SELECT is answered by a fake session in
the FakeSession/FakeResult style of test_llm_budget.py; commit/refresh are
no-ops that just count.
"""

import uuid

import pytest
from fastapi import HTTPException

from app.api.v1.agent import UpdateProposalRequest, update_proposal
from app.models.proposal import Proposal


class FakeResult:
    def __init__(self, scalar):
        self._scalar = scalar

    def scalar_one_or_none(self):
        return self._scalar


class FakeSession:
    def __init__(self, proposal):
        self.proposal = proposal
        self.commits = 0

    async def execute(self, stmt):
        return FakeResult(self.proposal)

    async def commit(self):
        self.commits += 1

    async def refresh(self, obj):
        pass


def _proposal(state="pending_review", **kw):
    return Proposal(
        id=str(uuid.uuid4()), type="release_notes", state=state,
        content={"markdown": "draft"}, reasoning="because", **kw,
    )


async def _patch(proposal, body, user="Sarah%20Chen"):
    db = FakeSession(proposal)
    res = await update_proposal(
        proposal.id if proposal else uuid.uuid4(),
        UpdateProposalRequest(**body),
        x_user_name=user,
        db=db,
    )
    return res, db


async def test_edit_pending_markdown_before_approval():
    res, db = await _patch(_proposal(), {"content": {"markdown": "edited"}})
    assert res.content == {"markdown": "edited"}
    assert res.reasoning == "because"  # not sent → untouched
    assert res.execution_result == {"edited_before_approval": True, "edited_by": "Sarah Chen"}
    assert db.commits == 1


async def test_reasoning_only_leaves_content_alone_and_keeps_old_result_keys():
    p = _proposal(execution_result={"note": "earlier"})
    res, _ = await _patch(p, {"reasoning": "tighter"})
    assert res.reasoning == "tighter"
    assert res.content == {"markdown": "draft"}
    assert res.execution_result == {
        "note": "earlier", "edited_before_approval": True, "edited_by": "Sarah Chen",
    }


async def test_approved_proposal_is_rejected_with_400_and_no_commit():
    db = FakeSession(_proposal("approved"))
    with pytest.raises(HTTPException) as exc:
        await update_proposal(uuid.uuid4(), UpdateProposalRequest(reasoning="late"), db=db)
    assert exc.value.status_code == 400
    assert db.commits == 0


async def test_unknown_id_is_404():
    with pytest.raises(HTTPException) as exc:
        await _patch(None, {"reasoning": "x"})
    assert exc.value.status_code == 404


async def test_empty_body_is_400():
    with pytest.raises(HTTPException) as exc:
        await _patch(_proposal(), {})
    assert exc.value.status_code == 400


async def test_missing_name_records_unknown_editor():
    res, _ = await _patch(_proposal(), {"reasoning": "x"}, user=None)
    assert res.execution_result["edited_by"] == "unknown"
