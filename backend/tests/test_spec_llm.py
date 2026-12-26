"""The shared groom / triage helpers (``spec_llm``) and the two real adapters
that delegate to them.

No network, no key, no DB: ``spec_llm._llm`` answers a fake provider that
records every call and returns (or raises) what the case queued. The adapters
are constructed from config only — their constructors do no I/O — with the two
helpers replaced by recorders, so a reintroduced copy of the prompts in an
adapter goes red here instead of drifting from the one in ``spec_llm``.
"""

import logging

import pytest

from app.config import settings
from app.integrations import spec_llm
from app.integrations.azure_devops_coding_agent import AzureDevOpsCodingAgent
from app.integrations.claude_code_coding_agent import ClaudeCodeCodingAgent
from app.integrations.coding_agent import AgentSpec, Suitability

TASK = {
    "id": 4121,
    "title": "Order number generator",
    "description": "Sequential per store",
    "technology": "Go",
}
SPEC = AgentSpec(task_id="4121", summary="S", acceptance=["a"])
GROOM_SYSTEM = "You groom delivery work items into executable specs. Be concrete."
TRIAGE_SYSTEM = (
    "Classify whether a coding agent should attempt this task. Favor well-scoped, "
    "low-ambiguity, test-covered work."
)


class _Provider:
    """One ``complete_structured`` answer (or error), every call recorded."""

    def __init__(self, answer=None, error=None):
        self.answer, self.error, self.calls = answer, error, []

    async def complete_structured(self, messages, response_model):
        self.calls.append((messages, response_model))
        if self.error is not None:
            raise self.error
        return self.answer


def _rig(monkeypatch, answer=None, error=None):
    provider = _Provider(answer, error)

    async def fake_llm():
        return provider

    monkeypatch.setattr(spec_llm, "_llm", fake_llm)
    return provider


# --- groom ------------------------------------------------------------------------


async def test_groom_sends_the_item_and_maps_the_model_answer(monkeypatch):
    provider = _rig(
        monkeypatch,
        spec_llm._GroomOut(
            summary="S", acceptance=["a", "b"], target_dirs=["backend/app"], include_tests=True
        ),
    )

    spec = await spec_llm.groom_task(TASK)

    messages, model = provider.calls[0]
    assert model is spec_llm._GroomOut
    assert messages[0] == {"role": "system", "content": GROOM_SYSTEM}
    user = messages[1]
    assert user["role"] == "user"
    assert (
        "Title: Order number generator\nDescription: Sequential per store\nTechnology: Go\n"
        in user["content"]
    )
    assert user["content"].endswith(
        "Produce a build spec: summary, acceptance criteria, target_dirs, include_tests."
    )
    assert spec == AgentSpec(
        task_id="4121",
        summary="S",
        acceptance=["a", "b"],
        target_dirs=["backend/app"],
        include_tests=True,
        notes="Sequential per store",
    )


async def test_groom_keeps_tests_on_whenever_the_config_requires_them(monkeypatch):
    _rig(monkeypatch, spec_llm._GroomOut(summary="S", include_tests=False))

    monkeypatch.setattr(settings, "require_tests", True)
    assert (await spec_llm.groom_task(TASK)).include_tests is True
    monkeypatch.setattr(settings, "require_tests", False)
    assert (await spec_llm.groom_task(TASK)).include_tests is False


async def test_groom_keeps_the_models_tests_when_the_config_does_not_insist(monkeypatch):
    _rig(monkeypatch, spec_llm._GroomOut(summary="S", include_tests=True))
    monkeypatch.setattr(settings, "require_tests", False)

    assert (await spec_llm.groom_task(TASK)).include_tests is True


async def test_groom_falls_back_to_the_template_when_the_model_fails(monkeypatch, caplog):
    _rig(monkeypatch, error=RuntimeError("503 upstream"))
    monkeypatch.setattr(settings, "require_tests", True)

    with caplog.at_level(logging.WARNING, logger="app.integrations.spec_llm"):
        spec = await spec_llm.groom_task(TASK)

    assert spec == AgentSpec(
        task_id="4121",
        summary="Implement: Order number generator",
        acceptance=["Implements the work item", "Tests added", "CI green"],
        target_dirs=[],
        include_tests=True,
        notes="Sequential per store",
    )
    assert "groom LLM failed" in caplog.text and "503 upstream" in caplog.text


async def test_groom_template_follows_require_tests_too(monkeypatch):
    _rig(monkeypatch, error=RuntimeError("503 upstream"))
    monkeypatch.setattr(settings, "require_tests", False)

    assert (await spec_llm.groom_task(TASK)).include_tests is False


# --- triage -----------------------------------------------------------------------


async def test_triage_sends_the_spec_and_maps_the_verdict(monkeypatch):
    provider = _rig(
        monkeypatch,
        spec_llm._TriageOut(suitable=False, reason="needs a browser", confidence="high"),
    )

    out = await spec_llm.triage_spec(TASK, SPEC)

    messages, model = provider.calls[0]
    assert model is spec_llm._TriageOut
    assert messages[0] == {"role": "system", "content": TRIAGE_SYSTEM}
    assert messages[1] == {"role": "user", "content": "Spec: S\nAcceptance: ['a']"}
    assert out == Suitability(suitable=False, reason="needs a browser", confidence="high")


async def test_triage_whitelists_the_confidence(monkeypatch):
    _rig(monkeypatch, spec_llm._TriageOut(suitable=True, reason="r", confidence="very high"))
    assert (await spec_llm.triage_spec(TASK, SPEC)).confidence == "medium"

    _rig(monkeypatch, spec_llm._TriageOut(suitable=True, reason="r", confidence="low"))
    assert (await spec_llm.triage_spec(TASK, SPEC)).confidence == "low"


async def test_triage_defaults_to_suitable_at_low_confidence_when_the_model_fails(
    monkeypatch, caplog
):
    _rig(monkeypatch, error=RuntimeError("503 upstream"))

    with caplog.at_level(logging.WARNING, logger="app.integrations.spec_llm"):
        out = await spec_llm.triage_spec(TASK, SPEC)

    assert out == Suitability(
        suitable=True, reason="Default triage (LLM unavailable).", confidence="low"
    )
    assert "triage LLM failed" in caplog.text


# --- both adapters delegate --------------------------------------------------------


def _azure():
    return AzureDevOpsCodingAgent(
        org_url="https://dev.azure.com/org", project="proj", repo_id="repo", pat="pat"
    )


def _claude():
    return ClaudeCodeCodingAgent(
        org_url="https://dev.azure.com/org", project="proj", default_repo="repo", pat="pat"
    )


@pytest.mark.parametrize("make", [_azure, _claude], ids=["azure_devops", "claude_code"])
async def test_adapters_groom_and_triage_through_spec_llm(monkeypatch, make):
    verdict = Suitability(suitable=True, reason="r", confidence="low")
    seen = []

    async def groom(task):
        seen.append(("groom", task))
        return SPEC

    async def triage(task, spec):
        seen.append(("triage", task, spec))
        return verdict

    monkeypatch.setattr(spec_llm, "groom_task", groom)
    monkeypatch.setattr(spec_llm, "triage_spec", triage)
    agent = make()

    assert await agent.groom(TASK) is SPEC
    assert await agent.triage(TASK, SPEC) is verdict
    assert seen == [("groom", TASK), ("triage", TASK, SPEC)]
