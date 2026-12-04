"""Pure tests for the sprint retro digest (issue #82).

Mirrors test_release_notes (whose fakes it reuses): no network, no DB, the LLM
helper monkeypatched, the session replaying canned results in call order.
"""

from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient

import app.services.sprint_service as sprint_service_module
from app.database import get_db
from app.integrations.demo_llm import demo_completion
from app.main import app
from app.models.proposal import Proposal
from app.models.standup import StandupRound
from app.models.task import Task
from app.services.proposal_executor import execute
from test_release_notes import (
    MARKDOWN,
    SPRINT_ID,
    FakeDB,
    FakeLLM,
    FakeResult,
    _boom,
    make_sprint,
    override,
)

STANDUP_TEXT = (
    "Storefront is tracking well to close sprint 2403; the data-platform review "
    "needs an owner today."
)


def sprint_tasks():
    def t(title, ext, status):
        return Task(id=str(uuid4()), title=title, external_id=ext, status=status)

    return [
        t("Order status page", "4105", "done"),
        t("Group invites on iOS", "4112", "done"),
        t("Dynamic order templates", "4120", "in_progress"),
    ]


def retro_db(pending=None, rounds=None):
    """Canned results in the order draft_retro executes queries."""
    sprint = make_sprint()
    return FakeDB(
        [
            FakeResult(sprint),  # get_sprint
            FakeResult(pending or []),  # pending retro_digest proposals
            FakeResult(sprint),  # get_sprint_tasks existence check
            FakeResult(sprint_tasks()),
            FakeResult(SimpleNamespace(pts=0, pts_done=0, items=3, items_done=2)),  # work_units
            FakeResult(rounds or []),  # analyzed standup rounds in the window
        ]
    )


def test_post_creates_pending_retro_proposal_with_standup_signal(monkeypatch):
    llm = FakeLLM()
    monkeypatch.setattr(sprint_service_module, "groq_chat", llm)
    round_ = StandupRound(status="analyzed", trigger="scheduled", summary={"summary": STANDUP_TEXT})
    db = retro_db(rounds=[round_])
    app.dependency_overrides[get_db] = override(db)
    try:
        r = TestClient(app).post(f"/api/v1/sprints/{SPRINT_ID}/retro")
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["type"] == "retro_digest"
        assert body["state"] == "pending_review"
        assert body["created_by_agent"] == "retro"
        assert body["content"] == {"sprint_id": SPRINT_ID, "markdown": MARKDOWN}
        # The prompt carried shipped + carried items, the points line and the standup summary.
        prompt = llm.prompts[0]
        assert "Order status page" in prompt and "#4105" in prompt
        assert "Dynamic order templates" in prompt and "#4120" in prompt
        assert STANDUP_TEXT in prompt
        assert "2 of 3 items done" in prompt
        assert len(db.added) == 1
    finally:
        app.dependency_overrides.clear()


def test_second_retro_while_pending_is_409(monkeypatch):
    monkeypatch.setattr(sprint_service_module, "groq_chat", _boom)
    existing = Proposal(
        type="retro_digest",
        state="pending_review",
        content={"sprint_id": SPRINT_ID, "markdown": "earlier draft"},
    )
    db = retro_db(pending=[existing])
    app.dependency_overrides[get_db] = override(db)
    try:
        r = TestClient(app).post(f"/api/v1/sprints/{SPRINT_ID}/retro")
        assert r.status_code == 409
        assert "pending review" in r.json()["detail"]
        assert not db.added
    finally:
        app.dependency_overrides.clear()


def test_active_sprint_is_400(monkeypatch):
    monkeypatch.setattr(sprint_service_module, "groq_chat", _boom)
    active = make_sprint()
    active.status = "active"
    db = FakeDB([FakeResult(active)])
    app.dependency_overrides[get_db] = override(db)
    try:
        r = TestClient(app).post(f"/api/v1/sprints/{SPRINT_ID}/retro")
        assert r.status_code == 400
        assert "completed" in r.json()["detail"]
        assert not db.added
    finally:
        app.dependency_overrides.clear()


def test_unknown_sprint_is_404(monkeypatch):
    monkeypatch.setattr(sprint_service_module, "groq_chat", _boom)
    db = FakeDB([FakeResult(None)])
    app.dependency_overrides[get_db] = override(db)
    try:
        r = TestClient(app).post(f"/api/v1/sprints/{uuid4()}/retro")
        assert r.status_code == 404
    finally:
        app.dependency_overrides.clear()


def test_demo_mode_replays_markdown_retro():
    out = demo_completion(
        [
            {"role": "system", "content": "You are an agile coach drafting a sprint retrospective."},
            {
                "role": "user",
                "content": (
                    "Draft a sprint retro for Sprint 2403 (2026-11-02 to 2026-11-15). "
                    '2 of 3 items done.\nShipped items (facts): [{"item": "#4105"}]'
                ),
            },
        ]
    )
    assert out.lstrip().startswith("## Sprint 2403")
    assert "## Recurring blockers" in out and "#4105" in out
    assert not out.lstrip().startswith("{")  # markdown, never JSON


def retro_proposal(markdown=MARKDOWN):
    return Proposal(
        type="retro_digest", state="approved",
        content={"sprint_id": SPRINT_ID, "markdown": markdown},
    )


async def test_approve_writes_retro_to_sprint():
    p = retro_proposal()
    sprint = make_sprint()
    db = FakeDB([FakeResult(sprint)])
    await execute(p, "mahmoud", db)
    assert sprint.retrospective_notes == MARKDOWN
    assert p.state == "executed"
    assert p.execution_result["action"] == "save_retro"
    assert p.execution_result["saved"] is True


async def test_retro_skips_without_session_or_sprint():
    p = retro_proposal()
    await execute(p, "mahmoud", None)
    assert p.execution_result["saved"] is False
    assert p.state == "approved"

    p = retro_proposal()
    await execute(p, "mahmoud", FakeDB([FakeResult(None)]))
    assert p.execution_result["saved"] is False
    assert "not found" in p.execution_result["note"]
    assert p.state == "approved"


async def test_edited_markdown_is_what_lands():
    p = retro_proposal(markdown="## Edited by Sarah")
    sprint = make_sprint()
    await execute(p, "sarah", FakeDB([FakeResult(sprint)]))
    assert sprint.retrospective_notes == "## Edited by Sarah"
