"""Pure tests for DEMO_MODE response replay (issue #2).

Same philosophy as test_github_provider: no network, no DB, no fixtures —
craft prompts, call the selector, assert the contract each caller's parser
depends on (the JSON shapes groq_json/extract_json must be able to read, the
determinism of the prompt-hash bucketing, and the zero-key replay through the
groq_chat choke point).
"""

import asyncio
import uuid

from app.config import settings
from app.integrations.demo_llm import demo_completion
from app.services.groq_client import extract_json, groq_chat


def msg(prompt: str, system: str = "You are a helpful assistant.") -> list[dict]:
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": prompt},
    ]


# Prompt fragments copied from the real callers — the markers the selector
# keys on must stay in sync with what the services actually send.
STANDUP = "Analyze today's standup. For each team member I provide yesterday/today/blockers."
BLOCKERS = "Blocked or stuck work items from Azure DevOps (facts, do not change them):"
PLAN = "Plan Sprint 2404.\n\nCandidate backlog items (pick only from these, by 'item'):"
DRAFTS = "Draft acceptance criteria for these backlog items (facts, do not change the titles):"
RELEASE = "Release readiness facts (computed, do not change the status):"
BRIEF = "Write the morning brief for 2026-11-15 from the live delivery data below."
TRIAGE = "Decide whether this task is suitable for an autonomous AI coding agent."
TRANSCRIPT = "Extract the standup updates from this meeting transcript."
SPEC_CHECK = "Check whether this diff meets each acceptance criterion of its spec."
ASK_SYSTEM = (
    "You are the delivery manager for this organization, answering a busy executive."
)


def test_each_agent_kind_replays_parseable_json_with_expected_shape():
    shapes = {
        STANDUP: ({"blockers", "risks", "recommendations", "summary"}, list),
        BLOCKERS: ({"actions", "recommendations", "summary"}, dict),
        PLAN: ({"sprintGoal", "proposedItems", "recommendations"}, list),
        DRAFTS: ({"items"}, list),
        RELEASE: ({"recommendation"}, str),
        BRIEF: (
            {"headline", "shipped", "ai_delivered", "risks", "needs_decision", "numbers", "narrative"},
            str,
        ),
        TRIAGE: ({"suitable", "confidence", "reason"}, str),
        TRANSCRIPT: ({"speakers"}, list),
        SPEC_CHECK: ({"criteria"}, list),
    }
    for prompt, (keys, blockers_type) in shapes.items():
        data = extract_json(demo_completion(msg(prompt)))
        missing = keys - data.keys()
        assert not missing, f"{prompt[:30]}... missing keys: {missing}"
        if prompt == TRANSCRIPT:
            assert all({"speaker", "member", "yesterday", "today", "blocked"} <= s.keys() for s in data["speakers"])
        if prompt == STANDUP:
            for b in data["blockers"]:
                assert {"member", "issue", "severity", "suggestedAction"} <= b.keys()
                assert b["severity"] in ("High", "Medium", "Low")
        if prompt == BLOCKERS:
            assert isinstance(data["actions"], blockers_type)
        if prompt == DRAFTS:
            # the three items the seed (#147) leaves blank, each drafted with criteria
            assert {i["item"] for i in data["items"]} == {"#4108", "#4110", "#4121"}
            assert all(i["description"] and len(i["acceptance_criteria"]) >= 2 for i in data["items"])
        if prompt == TRIAGE:
            assert data["suitable"] in (True, False)
            assert data["confidence"] in ("low", "medium", "high")
        if prompt == SPEC_CHECK:
            # one entry per criterion of the mock spec, in order
            assert len(data["criteria"]) == 3
            assert all({"met", "note"} <= r.keys() for r in data["criteria"])


def test_ask_questions_get_markdown_not_json():
    for q in ("What should I worry about this week?", "Who is blocked?"):
        out = demo_completion(msg(q, ASK_SYSTEM))
        assert out and not out.lstrip().startswith("{")
        assert "**" in out and "\n-" in out  # executive-tone markdown


def test_selection_is_deterministic_but_varies_by_prompt():
    for prompt in (STANDUP, ASK_SYSTEM, TRIAGE):
        base = demo_completion(msg(prompt + " seed"))
        assert demo_completion(msg(prompt + " seed")) == base
    standups = {
        demo_completion(msg(f"{STANDUP} round {i}")) for i in range(12)
    }
    asks = {
        demo_completion(msg(f"question number {i}", ASK_SYSTEM)) for i in range(12)
    }
    assert len(standups) > 1 and len(asks) > 1  # repeat asks feel alive


def test_groq_chat_replays_without_any_api_key():
    was_demo, was_key = settings.demo_mode, settings.groq_api_key
    settings.demo_mode, settings.groq_api_key = True, ""
    try:
        content = asyncio.run(groq_chat(msg(STANDUP)))
        assert "summary" in extract_json(content)
        assert asyncio.run(groq_chat(msg("How is the sprint going?", ASK_SYSTEM)))
    finally:
        settings.demo_mode, settings.groq_api_key = was_demo, was_key


def test_analyze_endpoint_replays_in_demo_mode_without_key():
    """POST /agent/analyze must work with DEMO_MODE=true and no key (issue #10)."""
    from app.api.v1.agent import AnalyzeRequest, analyze_with_ai

    was_demo, was_key = settings.demo_mode, settings.groq_api_key
    settings.demo_mode, settings.groq_api_key = True, ""
    try:
        resp = asyncio.run(analyze_with_ai(AnalyzeRequest(prompt=STANDUP)))
        assert resp.content.strip()
        assert resp.model == settings.groq_model
    finally:
        settings.demo_mode, settings.groq_api_key = was_demo, was_key


def test_analyze_endpoint_503_without_key_when_not_demo():
    from fastapi import HTTPException

    from app.api.v1.agent import AnalyzeRequest, analyze_with_ai

    was_demo, was_key = settings.demo_mode, settings.groq_api_key
    settings.demo_mode, settings.groq_api_key = False, ""
    try:
        import pytest

        with pytest.raises(HTTPException) as exc:
            asyncio.run(analyze_with_ai(AnalyzeRequest(prompt="analyze")))
        assert exc.value.status_code == 503
    finally:
        settings.demo_mode, settings.groq_api_key = was_demo, was_key


def test_analyze_endpoint_translates_groq_error_to_502():
    from fastapi import HTTPException

    import app.api.v1.agent as agent_api
    from app.api.v1.agent import AnalyzeRequest, analyze_with_ai
    from app.services.groq_client import GroqError

    async def boom(*args, **kwargs):
        raise GroqError("Groq API error: boom")

    real_chat = agent_api.groq_chat
    agent_api.groq_chat = boom
    was_demo, was_key = settings.demo_mode, settings.groq_api_key
    settings.demo_mode, settings.groq_api_key = False, "fake-key-for-guard"
    try:
        import pytest

        with pytest.raises(HTTPException) as exc:
            asyncio.run(analyze_with_ai(AnalyzeRequest(prompt="analyze")))
        assert exc.value.status_code == 502 and "boom" in exc.value.detail
    finally:
        agent_api.groq_chat = real_chat
        settings.demo_mode, settings.groq_api_key = was_demo, was_key


def test_ask_endpoint_replays_in_demo_mode_without_key(monkeypatch):
    """POST /agent/ask must work with DEMO_MODE=true and no key (issue #71)."""
    from app.api.v1.agent import AskRequest, ask_delivery_manager
    from app.services.ask_service import AskService

    async def no_snapshot(self):  # the DB read lives here; stub it out
        return {}

    monkeypatch.setattr(AskService, "assemble_snapshot", no_snapshot)
    was_demo, was_key = settings.demo_mode, settings.groq_api_key
    settings.demo_mode, settings.groq_api_key = True, ""
    try:
        resp = asyncio.run(
            ask_delivery_manager(
                AskRequest(question="What should I worry about this sprint?"), db=None
            )
        )
        assert resp.answer.strip() and "**" in resp.answer  # markdown, not JSON
        assert resp.generated_at is not None
    finally:
        settings.demo_mode, settings.groq_api_key = was_demo, was_key


def test_ask_endpoint_503_without_key_when_not_demo():
    from fastapi import HTTPException

    from app.api.v1.agent import AskRequest, ask_delivery_manager

    was_demo, was_key = settings.demo_mode, settings.groq_api_key
    settings.demo_mode, settings.groq_api_key = False, ""
    try:
        import pytest

        with pytest.raises(HTTPException) as exc:
            asyncio.run(ask_delivery_manager(AskRequest(question="what slipped?"), db=None))
        assert exc.value.status_code == 503
    finally:
        settings.demo_mode, settings.groq_api_key = was_demo, was_key


def test_agent_request_task_replays_in_demo_mode_without_key(monkeypatch):
    """POST /agent/request -> _process_agent_request must need no key in demo (issue #81)."""
    from app.models.proposal import Proposal
    from app.tasks import agent_tasks

    class Result:
        def __init__(self, obj):
            self._obj = obj

        def scalar_one_or_none(self):
            return self._obj

    class Session:
        def __init__(self, proposal):
            self.proposal = proposal

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def execute(self, stmt):
            return Result(self.proposal)

        async def commit(self):
            pass

        async def rollback(self):
            pass

    proposal = Proposal(state="draft")

    def fake_session():
        return Session(proposal)

    async def deep_agent_must_not_run(**kwargs):
        raise AssertionError("deep agent invoked in demo mode")

    monkeypatch.setattr(agent_tasks, "_create_async_session", fake_session)
    monkeypatch.setattr("app.agents.deep_agent.invoke_delivery_agent", deep_agent_must_not_run)
    was_demo, was_key = settings.demo_mode, settings.groq_api_key
    settings.demo_mode, settings.groq_api_key = True, ""
    try:
        out = asyncio.run(
            agent_tasks._process_agent_request(str(uuid.uuid4()), "echo", {"message": "echo this"})
        )
        assert out["status"] == "completed"
        assert proposal.state == "pending_review"
        assert proposal.content["content"].strip()
        assert proposal.created_by_agent == "demo"
    finally:
        settings.demo_mode, settings.groq_api_key = was_demo, was_key


def test_demo_responses_stay_in_the_fictional_world():
    corpus = "\n".join(
        demo_completion(msg(p))
        for p in (STANDUP, BLOCKERS, PLAN, DRAFTS, RELEASE, BRIEF, TRIAGE, SPEC_CHECK)
    ) + "\n".join(demo_completion(msg(f"q{i}", ASK_SYSTEM)) for i in range(3))
    assert "2403" in corpus or "Storefront" in corpus or "Loyalty" in corpus
    for real in ("Microsoft", "Azure OpenAI", "OpenAI, Inc", "Groq"):
        assert real not in corpus
