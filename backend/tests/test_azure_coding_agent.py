"""Pure tests for the Azure DevOps coding agent (issue #206).

No network, no LLM: ``httpx.MockTransport`` records every call (method, URL,
JSON body, the Basic auth header, the read timeout) and answers queued
``(status, body)`` pairs; ``_llm`` is an instance-level recorder.
"""

import base64
import json

import httpx
import pytest

from app.integrations.azure_devops_coding_agent import AzureDevOpsCodingAgent, _Changeset
from app.integrations.coding_agent import (
    AgentRunResult,
    AgentSpec,
    CIStatus,
    CodingAgentError,
    NoRepoConfiguredError,
)

ORG = "https://dev.azure.com/acme"
REPOS = f"{ORG}/acme/_apis/git/repositories"
AUTH = "Basic " + base64.b64encode(b":pat").decode()
WEB = "https://dev.azure.com/acme/acme/_build?buildId=7"
NO_BRANCH = (200, {"value": []})  # the feature branch does not exist yet
BASE_REF = (200, {"value": [{"objectId": "base", "name": "refs/heads/main"}]})
C1_REF = (200, {"value": [{"objectId": "c1", "name": "refs/heads/agent/T-1"}]})


def spec(**kw):
    return AgentSpec(task_id="T-1", summary="Add a health endpoint", **kw)


def mount(*, reply=None, status=200, **kwargs):
    """An agent on a recording transport answering queued ``(status, body)`` pairs."""
    calls: list[dict] = []
    queued = list(reply or [])

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(
            {
                "method": request.method,
                "url": str(request.url),
                "json": json.loads(request.content) if request.content else None,
                "auth": request.headers["Authorization"],
                "read_timeout": request.extensions["timeout"]["read"],
            }
        )
        if queued:
            code, body = queued.pop(0)
            return httpx.Response(code, json=body)
        return httpx.Response(status, json={})

    transport = httpx.MockTransport(handler)
    agent = AzureDevOpsCodingAgent(ORG + "/", "acme", "Repo", "pat", transport=transport, **kwargs)
    return agent, calls


def changeset(*changes, commit_message="Add health"):
    return _Changeset(
        commit_message=commit_message,
        changes=[
            {"path": p, "content": c, **(extra[0] if extra else {})} for p, c, *extra in changes
        ],
    )


def llm(agent, answer):
    """Replace ``_llm`` with a recorder answering ``answer`` to complete_structured."""
    seen = []

    class _Provider:
        async def complete_structured(self, **kwargs):
            seen.append(kwargs)
            return answer

    async def _llm():
        return _Provider()

    agent._llm = _llm
    return seen


# --- construction -------------------------------------------------------------------


def test_construction_requires_org_project_and_repo_and_strips_the_slash():
    with pytest.raises(NoRepoConfiguredError, match="azure_repo_project"):
        AzureDevOpsCodingAgent(ORG, "", "Repo", "pat")
    with pytest.raises(NoRepoConfiguredError):
        AzureDevOpsCodingAgent("", "acme", "Repo", "pat")
    with pytest.raises(NoRepoConfiguredError):
        AzureDevOpsCodingAgent(ORG, "acme", "", "pat")
    a = AzureDevOpsCodingAgent(ORG + "/", "acme", "Repo", "pat", pipeline_id="12")
    assert a.org_url == ORG
    assert a.pipeline_id == "12"
    assert a._auth_header == AUTH


async def test_every_call_carries_the_pat_as_basic_auth_and_the_timeout():
    a, calls = mount(reply=[NO_BRANCH, BASE_REF, (201, {})], timeout=5.0)
    async with a._client() as client:
        await a._push_branch(client, "b", _Changeset(commit_message=""))
    assert [c["auth"] for c in calls] == [AUTH] * 3
    assert [c["read_timeout"] for c in calls] == [5.0] * 3
    assert calls[0]["url"] == f"{REPOS}/Repo/refs?filter=heads/b&api-version=7.1"


def test_raise_for_status_maps_4xx_to_a_coding_agent_error_truncated_to_500():
    with pytest.raises(CodingAgentError) as ei:
        AzureDevOpsCodingAgent._raise_for_status(httpx.Response(404, text="x" * 600))
    assert str(ei.value) == "Azure DevOps API error 404: " + "x" * 500
    with pytest.raises(CodingAgentError, match="API error 400"):
        AzureDevOpsCodingAgent._raise_for_status(httpx.Response(400, text="bad"))
    AzureDevOpsCodingAgent._raise_for_status(httpx.Response(204))
    AzureDevOpsCodingAgent._raise_for_status(httpx.Response(302))


# --- changeset -> diff ----------------------------------------------------------------


def test_render_diff_counts_added_lines_and_names_each_file():
    cs = changeset(
        ("app/a.py", "one\n\ntwo\n"),
        ("docs/b.md", "three", {"change_type": "add"}),
    )
    diff, added = AzureDevOpsCodingAgent._render_diff(cs)
    assert added == 4
    assert diff.splitlines() == [
        "diff --git a/app/a.py b/app/a.py",
        "+++ b/app/a.py",
        "+one",
        "+",
        "+two",
        "diff --git a/docs/b.md b/docs/b.md",
        "+++ b/docs/b.md",
        "+three",
    ]
    assert AzureDevOpsCodingAgent._render_diff(_Changeset(commit_message="m")) == ("", 0)


# --- Azure Repos plumbing ---------------------------------------------------------------


async def test_push_branch_without_a_default_branch_raises_before_any_push():
    a, calls = mount(reply=[NO_BRANCH, NO_BRANCH], default_branch="develop")
    async with a._client() as client:
        with pytest.raises(CodingAgentError, match="Default branch 'develop' not found"):
            await a._push_branch(client, "b", _Changeset(commit_message=""))
    assert [c["url"] for c in calls] == [
        f"{REPOS}/Repo/refs?filter=heads/b&api-version=7.1",
        f"{REPOS}/Repo/refs?filter=heads/develop&api-version=7.1",
    ]
    a, calls = mount(reply=[NO_BRANCH, (403, {"message": "nope"})])
    async with a._client() as client:
        with pytest.raises(CodingAgentError, match="403"):
            await a._push_branch(client, "b", _Changeset(commit_message=""), repo_id="Other")
    assert all("/Other/" in c["url"] for c in calls)


async def test_push_branch_posts_one_commit_off_the_base_ref_with_leading_slashes_added():
    a, calls = mount(reply=[NO_BRANCH, BASE_REF, (201, {"commits": []})])
    cs = changeset(
        ("app/a.py", "one\ntwo\n"),
        ("/docs/b.md", "three", {"change_type": "add"}),
    )
    async with a._client() as client:
        await a._push_branch(client, "agent/T-1", cs)
    assert [c["method"] for c in calls] == ["GET", "GET", "POST"]
    assert calls[0]["url"] == f"{REPOS}/Repo/refs?filter=heads/agent/T-1&api-version=7.1"
    assert calls[1]["url"] == f"{REPOS}/Repo/refs?filter=heads/main&api-version=7.1"
    assert calls[2]["url"] == f"{REPOS}/Repo/pushes?api-version=7.1"
    assert calls[2]["json"] == {
        "refUpdates": [{"name": "refs/heads/agent/T-1", "oldObjectId": "base"}],
        "commits": [
            {
                "comment": "Add health",
                "changes": [
                    {
                        "changeType": "edit",
                        "item": {"path": "/app/a.py"},
                        "newContent": {"content": "one\ntwo\n", "contentType": "rawtext"},
                    },
                    {
                        "changeType": "add",
                        "item": {"path": "/docs/b.md"},
                        "newContent": {"content": "three", "contentType": "rawtext"},
                    },
                ],
            }
        ],
    }
    a, calls = mount(reply=[NO_BRANCH, BASE_REF, (201, {})])
    async with a._client() as client:
        await a._push_branch(client, "b", _Changeset(commit_message=""), repo_id="Other")
    assert all("/Other/" in c["url"] for c in calls)
    assert calls[2]["json"]["commits"][0]["comment"] == "agent change"


async def test_push_branch_to_an_existing_branch_reads_its_own_ref_and_skips_the_default():
    a, calls = mount(reply=[C1_REF, (201, {})])
    async with a._client() as client:
        await a._push_branch(client, "agent/T-1", changeset(("app/a.py", "one")))
    assert [c["method"] for c in calls] == ["GET", "POST"]
    assert calls[0]["url"] == f"{REPOS}/Repo/refs?filter=heads/agent/T-1&api-version=7.1"
    assert calls[1]["json"]["refUpdates"] == [{"name": "refs/heads/agent/T-1", "oldObjectId": "c1"}]
    assert calls[1]["json"]["commits"][0]["changes"][0]["item"] == {"path": "/app/a.py"}


async def test_open_pr_posts_refs_and_a_clamped_title_and_returns_id_and_web_url():
    a, calls = mount(reply=[(201, {"pullRequestId": 42})])
    pr_id, pr_url = await a._open_pr("agent/T-1", AgentSpec(task_id="T-1", summary="T" * 250))
    assert (pr_id, pr_url) == ("42", f"{ORG}/acme/_git/Repo/pullrequest/42")
    assert len(calls) == 1  # no lookup when the create succeeded
    assert calls[0]["method"] == "POST"
    assert calls[0]["url"] == f"{REPOS}/Repo/pullrequests?api-version=7.1"
    assert calls[0]["json"] == {
        "sourceRefName": "refs/heads/agent/T-1",
        "targetRefName": "refs/heads/main",
        "title": "T" * 200,
        "description": "Opened by the delivery coding agent. Review before merge.",
    }
    a, calls = mount(reply=[(201, {"pullRequestId": 7})])
    _, pr_url = await a._open_pr("b", spec(), repo_id="Other")
    assert calls[0]["url"] == f"{REPOS}/Other/pullrequests?api-version=7.1"
    assert pr_url == f"{ORG}/acme/_git/Other/pullrequest/7"


async def test_open_pr_web_url_quotes_the_repo_name_like_the_git_client_does():
    a, calls = mount(reply=[(201, {"pullRequestId": 7})])
    _, pr_url = await a._open_pr("b", spec(), repo_id="My Repo")
    assert calls[0]["url"] == f"{REPOS}/My%20Repo/pullrequests?api-version=7.1"
    assert pr_url == f"{ORG}/acme/_git/My%20Repo/pullrequest/7"


async def test_open_pr_targets_the_configured_default_branch():
    a, calls = mount(reply=[(201, {"pullRequestId": 7})], default_branch="develop")
    await a._open_pr("b", spec())
    assert calls[0]["json"]["targetRefName"] == "refs/heads/develop"


async def test_open_pr_lets_a_transport_error_through_without_looking_up_an_active_pr():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        raise httpx.ConnectError("boom", request=request)

    transport = httpx.MockTransport(handler)
    a = AzureDevOpsCodingAgent(ORG, "acme", "Repo", "pat", transport=transport)
    with pytest.raises(httpx.ConnectError, match="boom"):
        await a._open_pr("b", spec())
    assert calls == ["POST"]  # the lookup is for a rejected create, not a dropped connection


async def test_open_pr_on_a_failed_create_reuses_the_active_pr_through_the_shared_transport():
    a, calls = mount(
        reply=[
            (409, {"message": "TF401180: an active pull request already exists"}),
            (200, {"value": [{"pullRequestId": 42}]}),
        ]
    )
    out = await a._open_pr("agent/T-1", spec())
    assert out == ("42", f"{ORG}/acme/_git/Repo/pullrequest/42")
    assert [c["method"] for c in calls] == ["POST", "GET"]
    assert calls[1]["url"] == (
        f"{REPOS}/Repo/pullrequests?searchCriteria.sourceRefName=refs/heads/agent/T-1"
        "&searchCriteria.status=active&api-version=7.1"
    )
    assert calls[1]["auth"] == AUTH
    assert calls[1]["read_timeout"] == 60.0


async def test_open_pr_re_raises_the_create_error_when_no_active_pr_exists():
    a, calls = mount(reply=[(409, {"message": "nope"}), (200, {"value": []})])
    with pytest.raises(CodingAgentError, match="409"):
        await a._open_pr("agent/T-1", spec())
    assert [c["method"] for c in calls] == ["POST", "GET"]


# --- the LLM call --------------------------------------------------------------------------


async def test_generate_changeset_sends_the_spec_and_appends_the_review_only_on_revise():
    a, _ = mount()
    seen = llm(a, _Changeset(commit_message="m"))
    s = spec(acceptance=["returns 200"], target_dirs=["app/"], include_tests=False)
    assert (await a._generate_changeset(s)).commit_message == "m"
    system, user = seen[0]["messages"]
    assert "minimal, correct, well-tested diffs" in system["content"]
    assert "Spec: Add a health endpoint" in user["content"]
    assert "Acceptance: ['returns 200']" in user["content"]
    assert "Target dirs: ['app/']" in user["content"]
    assert "Include tests: False" in user["content"]
    assert "review feedback" not in user["content"]
    assert seen[0]["response_model"] is _Changeset
    await a._generate_changeset(s, prior="add a test")
    assert len(seen) == 2
    assert seen[1]["messages"][1]["content"].endswith(
        "\nApply this review feedback to your previous attempt: add a test\n"
    )


# --- run / revise ----------------------------------------------------------------------

RUN_REPLIES = [
    NO_BRANCH,
    BASE_REF,
    (201, {"commits": []}),
    (201, {"pullRequestId": 42}),
]


async def test_run_pushes_then_opens_the_pr_and_reports_the_changeset():
    a, calls = mount(reply=RUN_REPLIES)
    llm(a, changeset(("app/a.py", "one\ntwo\n")))
    out = await a.run(spec(), "agent/T-1")
    assert [c["method"] + " " + c["url"].split("Repo/")[1].split("?")[0] for c in calls] == [
        "GET refs",
        "GET refs",
        "POST pushes",
        "POST pullrequests",
    ]
    assert calls[2]["json"]["refUpdates"][0]["name"] == "refs/heads/agent/T-1"
    assert out == AgentRunResult(
        branch_name="agent/T-1",
        diff="diff --git a/app/a.py b/app/a.py\n+++ b/app/a.py\n+one\n+two",
        diff_lines=2,
        pr_id="42",
        pr_url=f"{ORG}/acme/_git/Repo/pullrequest/42",
        cost=0.5,
        summary="Add health",
    )


async def test_run_with_no_changes_stops_before_any_http_call():
    a, calls = mount()
    llm(a, _Changeset(commit_message="nothing"))
    out = await a.run(spec(), "agent/T-1")
    assert out == AgentRunResult(
        branch_name="agent/T-1", empty=True, summary="Agent produced no changes."
    )
    assert calls == []


async def test_run_targets_the_repo_argument_when_given():
    a, calls = mount(reply=RUN_REPLIES)
    llm(a, changeset(("app/a.py", "one\n")))
    await a.run(spec(), "agent/T-1", repo="Other")
    assert all("/Other/" in c["url"] for c in calls)


async def test_run_on_an_existing_branch_pushes_onto_its_commit_and_reuses_the_active_pr():
    a, calls = mount(
        reply=[
            C1_REF,
            (201, {"commits": []}),
            (409, {"message": "TF401180: an active pull request already exists"}),
            (200, {"value": [{"pullRequestId": 42}]}),
        ]
    )
    llm(a, changeset(("app/a.py", "one")))
    out = await a.run(spec(), "agent/T-1")
    assert [c["method"] + " " + c["url"].split("Repo/")[1].split("?")[0] for c in calls] == [
        "GET refs",
        "POST pushes",
        "POST pullrequests",
        "GET pullrequests",
    ]
    assert calls[1]["json"]["refUpdates"][0]["oldObjectId"] == "c1"
    assert (out.pr_id, out.pr_url) == ("42", f"{ORG}/acme/_git/Repo/pullrequest/42")


async def test_revise_pushes_to_the_previous_branch_and_keeps_the_pr():
    a, calls = mount(reply=RUN_REPLIES[:3])
    seen = llm(a, changeset(("app/a.py", "fixed\n")))
    prev = AgentRunResult(branch_name="agent/T-1", pr_id="42", pr_url="u")
    out = await a.revise(spec(), prev, "the test was missing", repo="Other")
    assert [c["method"] for c in calls] == ["GET", "GET", "POST"]
    assert all("/Other/" in c["url"] for c in calls)
    assert calls[2]["json"]["refUpdates"][0]["name"] == "refs/heads/agent/T-1"
    assert seen[0]["messages"][1]["content"].count("review feedback") == 1
    assert out == AgentRunResult(
        branch_name="agent/T-1",
        diff=out.diff,
        diff_lines=1,
        pr_id="42",
        pr_url="u",
        cost=0.5,
        summary="Revised: Add health",
    )


async def test_revise_onto_a_pushed_branch_names_its_current_commit():
    a, calls = mount(reply=[C1_REF, (201, {})])
    llm(a, changeset(("app/a.py", "fixed")))
    prev = AgentRunResult(branch_name="agent/T-1", pr_id="42", pr_url="u")
    out = await a.revise(spec(), prev, "the test was missing")
    assert [c["method"] for c in calls] == ["GET", "POST"]
    assert calls[0]["url"] == f"{REPOS}/Repo/refs?filter=heads/agent/T-1&api-version=7.1"
    assert calls[1]["json"]["refUpdates"] == [{"name": "refs/heads/agent/T-1", "oldObjectId": "c1"}]
    assert (out.pr_id, out.pr_url, out.diff_lines) == ("42", "u", 1)


async def test_revise_with_no_changes_keeps_the_pr_and_touches_nothing():
    a, calls = mount()
    llm(a, _Changeset(commit_message=""))
    prev = AgentRunResult(branch_name="agent/T-1", pr_id="42", pr_url="u")
    out = await a.revise(spec(), prev, "x")
    assert out == AgentRunResult(branch_name="agent/T-1", pr_id="42", pr_url="u", empty=True)
    assert calls == []


# --- CI + merge --------------------------------------------------------------------------

BUILD_RUNNING = {
    "value": [
        {
            "id": 7,
            "status": "inProgress",
            "result": "none",
            "_links": {"web": {"href": WEB}},
        }
    ]
}


def build(status, result):
    return {
        "value": [{"id": 7, "status": status, "result": result, "_links": {"web": {"href": WEB}}}]
    }


async def test_ci_status_without_a_pipeline_is_success_and_never_calls_azure():
    a, calls = mount()
    assert await a.get_ci_status("42", "agent/T-1") == CIStatus(state="success")
    assert calls == []


async def test_ci_status_reads_the_newest_build_for_the_branch():
    a, calls = mount(reply=[(200, BUILD_RUNNING)], pipeline_id="12")
    out = await a.get_ci_status("42", "agent/T-1")
    assert calls[0]["url"] == (
        f"{ORG}/acme/_apis/build/builds?definitions=12&branchName=refs/heads/agent/T-1"
        "&$top=1&api-version=7.1"
    )
    assert out == CIStatus(state="running", build_id="7", url=WEB)
    a, _ = mount(reply=[(200, {"value": []})], pipeline_id="12")
    assert await a.get_ci_status("42", "b") == CIStatus(state="not_found")
    a, _ = mount(reply=[(200, build("completed", "succeeded"))], pipeline_id="12")
    assert (await a.get_ci_status("42", "b")).state == "success"
    a, _ = mount(reply=[(200, build("completed", "failed"))], pipeline_id="12")
    assert (await a.get_ci_status("42", "b")).state == "failed"
    a, _ = mount(reply=[(200, build("completed", "canceled"))], pipeline_id="12")
    assert (await a.get_ci_status("42", "b")).state == "failed"


async def test_merge_fetches_the_source_commit_then_completes_with_squash():
    commit = {"commitId": "src"}
    a, calls = mount(
        reply=[
            (200, {"lastMergeSourceCommit": commit}),
            (200, {"status": "completed", "lastMergeCommit": {"commitId": "m"}}),
        ]
    )
    out = await a.merge("42", repo="Other")
    assert [c["method"] for c in calls] == ["GET", "PATCH"]
    assert all(c["url"] == f"{REPOS}/Other/pullrequests/42?api-version=7.1" for c in calls)
    assert calls[0]["json"] is None
    assert calls[1]["json"] == {
        "status": "completed",
        "lastMergeSourceCommit": commit,
        "completionOptions": {"mergeStrategy": "squash", "deleteSourceBranch": True},
    }
    assert out.merged is True
    assert out.commit_id == "m"
    a, _ = mount(reply=[(200, {}), (200, {"status": "abandoned"})])
    out = await a.merge("42")
    assert out.merged is False
    assert out.commit_id is None
    a, _ = mount(reply=[(404, {"message": "gone"})])
    with pytest.raises(CodingAgentError, match="404"):
        await a.merge("42")
