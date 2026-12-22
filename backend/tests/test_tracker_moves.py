"""Approving a sprint plan / scope cut moves the items on the tracker.

Three provider branches (GitHub milestone, Linear cycle, Jira fix version) and
the executor that calls them. Same philosophy as the other provider tests: no
network, no fixtures — a fake transport replays canned responses in call order
and records what was sent; the executor runs against a session that answers
``Task.external_id`` lookups from a dict and a provider that records its calls.
"""
import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from app.config import settings
from app.integrations.github_task_provider import GitHubTaskProvider
from app.integrations.jira_task_provider import JiraTaskProvider
from app.integrations.linear_task_provider import LinearTaskProvider
from app.integrations.task_provider import ExternalSprint, ExternalTaskUpdate
from app.models.proposal import Proposal
from app.services import proposal_executor
from test_github_provider import issue as gh_issue
from test_jira_provider import issue as jira_issue
from test_linear_provider import FakeLinear, node


# --- provider branches -----------------------------------------------------------

class FakeGitHub(GitHubTaskProvider):
    """Records (method, path, params, json); replays canned responses — no network."""

    def __init__(self, responses):
        super().__init__(repo="acme/widgets", token="t")
        self.responses = list(responses)  # (method, path, json_body)
        self.calls = []

    async def get_task(self, external_id):
        return self._map_issue(gh_issue())

    async def _request(self, method, path, **kwargs):
        self.calls.append((method, path, kwargs.get("params"), kwargs.get("json")))
        want_method, want_path, body = self.responses.pop(0)
        assert (method, path) == (want_method, want_path), \
            f"expected {want_method} {want_path}, got {method} {path}"
        return httpx.Response(200, json=body, request=httpx.Request(method, path))


def test_github_sets_the_milestone_by_title_and_clears_with_null():
    # set: one milestones lookup, then the PATCH carries the number and nothing else
    p = FakeGitHub([
        ("GET", "/repos/acme/widgets/milestones", [{"number": 7, "title": "Sprint 24", "due_on": None}]),
        ("PATCH", "/repos/acme/widgets/issues/42", gh_issue(milestone={"number": 7, "title": "Sprint 24"})),
    ])
    t = asyncio.run(p.update_task("42", ExternalTaskUpdate(sprint_name="Sprint 24")))
    assert p.calls == [
        ("GET", "/repos/acme/widgets/milestones", {"state": "all", "per_page": 100}, None),
        ("PATCH", "/repos/acme/widgets/issues/42", None, {"milestone": 7}),
    ]
    assert t.sprint_name == "Sprint 24"
    # clear: no lookup, a null milestone
    p = FakeGitHub([("PATCH", "/repos/acme/widgets/issues/42", gh_issue())])
    asyncio.run(p.update_task("42", ExternalTaskUpdate(clear_sprint=True)))
    assert p.calls == [("PATCH", "/repos/acme/widgets/issues/42", None, {"milestone": None})]
    # an unknown milestone is loud, and before any PATCH
    p = FakeGitHub([("GET", "/repos/acme/widgets/milestones", [{"number": 7, "title": "Other"}])])
    with pytest.raises(ValueError, match="no milestone named"):
        asyncio.run(p.update_task("42", ExternalTaskUpdate(sprint_name="Sprint 24")))
    assert len(p.calls) == 1


def test_linear_sets_the_cycle_uuid_and_clears_with_null(monkeypatch):
    async def cycles(self):
        return [ExternalSprint(name="Sprint 24", path="linear:cycle:cyc-7", start_date=None, end_date=None)]

    monkeypatch.setattr(LinearTaskProvider, "list_sprints", cycles)
    # set: the uuid is the tail of the stable path list_sprints builds
    p = FakeLinear([{"issues": {"nodes": [node()]}},
                    {"issueUpdate": {"success": True, "issue": node()}}])
    asyncio.run(p.update_task("ENG-42", ExternalTaskUpdate(sprint_name="Sprint 24")))
    assert json.loads(p.queries[1][0]) == {"id": "uuid-42", "input": {"cycleId": "cyc-7"}}
    # clear: a null cycleId (Linear's documented removal), no lookup
    p = FakeLinear([{"issues": {"nodes": [node()]}},
                    {"issueUpdate": {"success": True, "issue": node()}}])
    asyncio.run(p.update_task("ENG-42", ExternalTaskUpdate(clear_sprint=True)))
    assert json.loads(p.queries[1][0]) == {"id": "uuid-42", "input": {"cycleId": None}}
    assert len(p.queries) == 2
    # an unknown cycle is loud, before the mutation
    p = FakeLinear([{"issues": {"nodes": [node()]}}])
    with pytest.raises(ValueError, match="no cycle named"):
        asyncio.run(p.update_task("ENG-42", ExternalTaskUpdate(sprint_name="Nope")))
    assert len(p.queries) == 1


class FakeJira(JiraTaskProvider):
    """Same fake as test_jira_provider's (defined inside its test there): canned
    (method, path, status, json) responses in call order, no network."""

    def __init__(self, responses):
        super().__init__(url="https://acme.atlassian.net", email="a@b.c", api_token="t")
        self.responses = list(responses)
        self.calls = []

    async def _request(self, method, path, **kwargs):
        self.calls.append((method, path, kwargs.get("json")))
        want_method, want_path, code, body = self.responses.pop(0)
        assert (method, path) == (want_method, want_path), \
            f"expected {want_method} {want_path}, got {method} {path}"
        return httpx.Response(code, json=body, request=httpx.Request(method, path))


def test_jira_sets_the_fix_version_by_id_and_clears_with_empty_list():
    # set: issue read, project key, versions, the PUT, the final re-read
    p = FakeJira([
        ("GET", "/rest/api/3/issue/NW-42", 200, jira_issue()),
        ("GET", "/rest/api/3/search", 200, {"issues": [{"key": "NW-7"}]}),
        ("GET", "/rest/api/3/project/NW/versions", 200, [{"id": "10001", "name": "Sprint 24"}]),
        ("PUT", "/rest/api/3/issue/NW-42", 204, None),
        ("GET", "/rest/api/3/issue/NW-42", 200,
         jira_issue(fields={"fixVersions": [{"name": "Sprint 24"}]})),
    ])
    updated = asyncio.run(p.update_task("NW-42", ExternalTaskUpdate(sprint_name="Sprint 24")))
    assert p.calls[3][2] == {"fields": {"fixVersions": [{"id": "10001"}]}}
    assert updated.sprint_name == "Sprint 24"
    # clear: an empty list, no lookup
    p = FakeJira([
        ("GET", "/rest/api/3/issue/NW-42", 200, jira_issue()),
        ("PUT", "/rest/api/3/issue/NW-42", 204, None),
        ("GET", "/rest/api/3/issue/NW-42", 200, jira_issue()),
    ])
    asyncio.run(p.update_task("NW-42", ExternalTaskUpdate(clear_sprint=True)))
    assert p.calls[1][2] == {"fields": {"fixVersions": []}}
    # an unknown version is loud, before the PUT
    p = FakeJira([
        ("GET", "/rest/api/3/issue/NW-42", 200, jira_issue()),
        ("GET", "/rest/api/3/search", 200, {"issues": [{"key": "NW-7"}]}),
        ("GET", "/rest/api/3/project/NW/versions", 200, [{"id": "10001", "name": "Other"}]),
    ])
    with pytest.raises(ValueError, match="no fix version named"):
        asyncio.run(p.update_task("NW-42", ExternalTaskUpdate(sprint_name="Sprint 24")))
    assert all(m != "PUT" for m, _, _ in p.calls)


# --- executor --------------------------------------------------------------------

class FakeResult:
    def __init__(self, rows):
        self._rows = list(rows)

    def scalars(self):
        return self

    def first(self):
        return self._rows[0] if self._rows else None

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None


class FakeSession:
    """Answers in call order; the sprint row first when one is given."""

    def __init__(self, sprint=None, ids=()):
        self.results = ([FakeResult([sprint])] if sprint else []) + [FakeResult([i]) for i in ids]
        self.stmts = []

    async def execute(self, stmt):
        self.stmts.append(str(stmt))
        assert self.results, "unexpected extra query"
        return self.results.pop(0)


class FakeProvider:
    def __init__(self, fail=()):
        self.calls = []
        self.fail = set(fail)

    async def update_task(self, external_id, changes):
        self.calls.append((external_id, changes))
        if external_id in self.fail:
            raise RuntimeError("boom")


def plan_proposal(refs=("42", "43"), target: str | None = "Sprint 24"):
    return Proposal(
        type="sprint_planning", state="approved", confidence="medium",
        # agent_analysis_service._save wraps the report: content = {content, report}
        content={"content": "plan", "report": {
            "targetSprint": target,
            "proposedItems": [{"id": f"#{r}", "title": f"T {r}", "url": None} for r in refs],
        }},
    )


def cut_proposal(refs=("42", "43")):
    return Proposal(
        type="scope_cut", state="approved", confidence="high",
        content={"sprint_id": "11111111-1111-1111-1111-111111111111", "defer": [f"#{r}" for r in refs],
                 "items": [{"item": f"#{r}", "title": f"T {r}"} for r in refs]},
    )


@pytest.fixture
def github(monkeypatch):
    provider = FakeProvider()
    monkeypatch.setattr(settings, "integration_provider", "github")
    monkeypatch.setattr(settings, "push_enabled", True)
    monkeypatch.setattr(proposal_executor, "get_task_provider", lambda: provider)
    return provider


async def test_plan_moves_every_item_and_executes(github):
    p = plan_proposal()
    session = FakeSession(ids=["t1", "t2"])
    await proposal_executor.execute(p, "mahmoud", session)
    assert p.state == "executed"  # nothing is left for a human
    r = p.execution_result
    assert (r["action"], r["targetSprint"], r["moved"], r["items"]) == (
        "apply_in_tracker", "Sprint 24", ["#42", "#43"], [])
    assert r["skipped"] == [] and r["failed"] == []
    assert "Moved 2 item(s) into 'Sprint 24' on the tracker (github)" in r["note"]
    assert github.calls == [("42", ExternalTaskUpdate(sprint_name="Sprint 24")),
                            ("43", ExternalTaskUpdate(sprint_name="Sprint 24"))]


async def test_scope_cut_clears_the_sprint_and_names_it(github):
    p = cut_proposal()
    session = FakeSession(sprint=SimpleNamespace(name="Sprint 24"), ids=["t1", "t2"])
    await proposal_executor.execute(p, "mahmoud", session)
    assert p.state == "executed"
    r = p.execution_result
    assert r["action"] == "apply_in_tracker" and r["targetSprint"] == "Sprint 24"
    assert r["moved"] == ["#42", "#43"]
    assert "out of 'Sprint 24'" in r["note"]
    assert github.calls == [("42", ExternalTaskUpdate(clear_sprint=True)),
                            ("43", ExternalTaskUpdate(clear_sprint=True))]
    # the sprint row was read once, before the two Task lookups
    assert "sprints.id" in session.stmts[0] and session.stmts[1].count("tasks.external_id") == 1


async def test_a_local_ref_and_a_failure_stay_on_the_checklist(github):
    github.fail = {"43"}
    p = plan_proposal(refs=("42", "43", "44"))
    session = FakeSession(ids=["t1", "t2", None])
    await proposal_executor.execute(p, "mahmoud", session)
    assert p.state == "approved"  # a human still has two rows to move
    r = p.execution_result
    assert r["moved"] == ["#42"]
    assert r["failed"] == ["#43: error: boom"]
    assert r["skipped"] == ["#44: not on the tracker"]
    assert [i["item"] for i in r["items"]] == ["#43", "#44"]
    assert "they need a human" in r["note"]
    assert len(github.calls) == 2  # the local ref never reached the provider


async def test_a_local_ref_alone_keeps_the_proposal_approved(github):
    # nothing failed, but one row is still on the checklist — a human has a step
    p = plan_proposal(refs=("42", "44"))
    await proposal_executor.execute(p, "mahmoud", FakeSession(ids=["t1", None]))
    assert p.state == "approved"
    r = p.execution_result
    assert (r["moved"], r["skipped"], r["failed"]) == (["#42"], ["#44: not on the tracker"], [])
    assert [i["item"] for i in r["items"]] == ["#44"]


async def test_a_plan_without_a_target_sprint_moves_nothing(github):
    # no sprint to name: nothing is sent (and nothing is cleared), the note says so honestly
    p = plan_proposal(target=None)
    await proposal_executor.execute(p, "mahmoud", FakeSession(ids=["t1", "t2"]))
    assert p.state == "approved"
    assert p.execution_result["action"] == "apply_in_ado"
    assert "Move these items into the sprint on github by hand" in p.execution_result["note"]
    assert "PUSH_ENABLED" not in p.execution_result["note"]
    assert github.calls == []


async def test_push_off_keeps_the_checklist_with_a_tracker_note(monkeypatch, github):
    monkeypatch.setattr(settings, "push_enabled", False)
    p = plan_proposal()
    await proposal_executor.execute(p, "mahmoud", FakeSession(ids=["t1", "t2"]))
    assert p.state == "approved"
    assert p.execution_result["action"] == "apply_in_ado"
    assert p.execution_result["note"].startswith("Tracker push is off (PUSH_ENABLED=false)")
    assert "'Sprint 24'" in p.execution_result["note"]
    assert [i["item"] for i in p.execution_result["items"]] == ["#42", "#43"]
    assert github.calls == []  # no lookup ran either


async def test_demo_provider_keeps_the_ado_checklist(monkeypatch):
    monkeypatch.setattr(settings, "integration_provider", "mock")
    monkeypatch.setattr(settings, "push_enabled", True)
    monkeypatch.setattr(proposal_executor, "get_task_provider",
                        lambda: pytest.fail("the mock provider must not be reached"))
    p = cut_proposal()
    await proposal_executor.execute(p, "mahmoud", FakeSession(sprint=SimpleNamespace(name="Sprint 24")))
    assert p.state == "approved"
    assert p.execution_result["action"] == "apply_in_ado"
    assert "move these items out of the sprint in ADO" in p.execution_result["note"]


async def test_gitlab_takes_tracker_moves_too(monkeypatch, github):
    """GitLab joined _TRACKER_PROVIDERS with its write side — its checklist no longer says ADO."""
    monkeypatch.setattr(settings, "integration_provider", "gitlab")
    p = plan_proposal()
    await proposal_executor.execute(p, "mahmoud", FakeSession(ids=["t1", "t2"]))
    assert p.state == "executed" and p.execution_result["moved"] == ["#42", "#43"]
    assert "on the tracker (gitlab)" in p.execution_result["note"]
    assert [c[0] for c in github.calls] == ["42", "43"]
