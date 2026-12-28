"""Pure tests for the Azure DevOps Git client (issue #197).

Same philosophy as test_telegram_client: no network, no DB — ``httpx.MockTransport``
records every call (method, URL, JSON body, the Basic auth header, the read
timeout) and answers a queued ``(status, body)`` pair.
"""

import base64
import json

import httpx
import pytest

from app.integrations.ado_git_client import AdoGitClient
from app.integrations.coding_agent import CodingAgentError

ORG = "https://dev.azure.com/acme"
REPOS = f"{ORG}/acme/_apis/git/repositories"
AUTH = "Basic " + base64.b64encode(b":pat").decode()
PR_URL = "https://dev.azure.com/acme/acme/_git/My%20Repo/pullrequest/"


def mount(*, reply=None, status=200, **kwargs):
    """A client on a recording transport answering queued ``(status, body)`` pairs.

    An exhausted queue answers ``status`` with an empty body. The client is built
    with ``ORG + "/"`` so the trailing-slash rule is pinned.
    """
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
    client = AdoGitClient(ORG + "/", "acme", "pat", transport=transport, **kwargs)
    return client, calls


async def test_every_call_carries_the_pat_as_basic_auth_the_timeout_and_the_api_version():
    client, calls = mount(reply=[(200, {"value": [{"name": "Repo"}]})])
    assert await client.list_repositories() == [{"name": "Repo"}]
    assert calls == [
        {
            "method": "GET",
            "url": f"{REPOS}?api-version=7.1",
            "json": None,
            "auth": AUTH,
            "read_timeout": 60.0,
        }
    ]
    client, calls = mount(reply=[(200, {"value": []})], timeout=5.0)
    await client.list_repositories()
    assert calls[0]["read_timeout"] == 5.0


async def test_get_repository_encodes_the_name_and_maps_404_to_none():
    client, calls = mount(reply=[(200, {"name": "My/Repo"})])
    assert await client.get_repository("My/Repo") == {"name": "My/Repo"}
    assert calls[0]["url"] == f"{REPOS}/My%2FRepo?api-version=7.1"  # one path segment
    client, _ = mount(status=404)
    assert await client.get_repository("My Repo") is None


async def test_create_repository_posts_the_name():
    client, calls = mount(reply=[(200, {"name": "Repo"})])
    assert await client.create_repository("Repo") == {"name": "Repo"}
    assert calls[0]["method"] == "POST"
    assert calls[0]["url"] == f"{REPOS}?api-version=7.1"
    assert calls[0]["json"] == {"name": "Repo"}


async def test_branch_head_picks_the_exact_ref_among_prefix_hits():
    refs = [
        {"name": "refs/heads/main-fix", "objectId": "fix"},
        {"name": "refs/heads/main", "objectId": "abc"},
    ]
    client, calls = mount(reply=[(200, {"value": refs})])
    assert await client.get_branch_head("Repo", "main") == "abc"
    assert calls[0]["url"] == f"{REPOS}/Repo/refs?filter=heads/main&api-version=7.1"
    client, _ = mount(reply=[(200, {"value": refs[:1]})])
    assert await client.get_branch_head("Repo", "main") is None  # present, not exact
    client, _ = mount(status=404)
    assert await client.get_branch_head("Repo", "main") is None  # brand-new empty repo


async def test_push_files_builds_one_commit_with_slash_prefixed_paths():
    client, calls = mount(reply=[(200, {"commits": []})])
    await client.push_files(
        "My Repo",
        "main",
        "0" * 40,
        [("src/a.py", "print(1)"), ("/docs/b.md", "# b")],  # keys match files as given
        "Seed",
        change_types={"src/a.py": "edit"},
    )
    assert calls[0]["url"] == f"{REPOS}/My%20Repo/pushes?api-version=7.1"
    assert calls[0]["json"] == {
        "refUpdates": [{"name": "refs/heads/main", "oldObjectId": "0" * 40}],
        "commits": [
            {
                "comment": "Seed",
                "changes": [
                    {
                        "changeType": "edit",  # where given …
                        "item": {"path": "/src/a.py"},
                        "newContent": {"content": "print(1)", "contentType": "rawtext"},
                    },
                    {
                        "changeType": "add",  # … and the default
                        "item": {"path": "/docs/b.md"},
                        "newContent": {"content": "# b", "contentType": "rawtext"},
                    },
                ],
            }
        ],
    }


async def test_list_item_paths_scopes_to_the_branch_drops_folders_and_treats_404_as_empty():
    items = [{"path": "/src", "isFolder": True}, {"path": "/src/a.py"}, {"path": None}]
    client, calls = mount(reply=[(200, {"value": items})])
    assert await client.list_item_paths("Repo", "feat/x") == {"src/a.py"}
    url = calls[0]["url"]
    assert url.startswith(f"{REPOS}/Repo/items?recursionLevel=Full")
    assert "versionDescriptor.version=feat%2Fx" in url
    assert "versionDescriptor.versionType=branch" in url
    assert url.endswith("&api-version=7.1")
    client, calls = mount(reply=[(200, {"value": items})])
    await client.list_item_paths("Repo")  # no branch → no versionDescriptor
    assert "versionDescriptor" not in calls[0]["url"]
    client, _ = mount(status=404)
    assert await client.list_item_paths("Repo", "main") == set()


async def test_create_pr_posts_the_refs_and_formats_the_web_url():
    client, calls = mount(reply=[(200, {"pullRequestId": 12})])
    assert await client.create_pr("My Repo", "feat", "main", "T", "D") == ("12", f"{PR_URL}12")
    assert calls[0]["url"] == f"{REPOS}/My%20Repo/pullrequests?api-version=7.1"
    assert calls[0]["json"] == {
        "sourceRefName": "refs/heads/feat",
        "targetRefName": "refs/heads/main",
        "title": "T",
        "description": "D",
    }


async def test_find_active_pr_returns_the_first_or_none():
    prs = [{"pullRequestId": 12}, {"pullRequestId": 13}]
    client, calls = mount(reply=[(200, {"value": prs})])
    assert await client.find_active_pr("My Repo", "feat") == ("12", f"{PR_URL}12")
    assert calls[0]["url"] == (
        f"{REPOS}/My%20Repo/pullrequests?searchCriteria.sourceRefName=refs/heads/feat"
        "&searchCriteria.status=active&api-version=7.1"
    )
    client, _ = mount(reply=[(200, {"value": []})])
    assert await client.find_active_pr("My Repo", "feat") is None


async def test_complete_pr_gets_the_last_source_commit_then_patches():
    commit = {"commitId": "abc"}
    client, calls = mount(
        reply=[(200, {"lastMergeSourceCommit": commit}), (200, {"status": "completed"})]
    )
    assert await client.complete_pr("My Repo", "12") == {"status": "completed"}
    url = f"{REPOS}/My%20Repo/pullrequests/12?api-version=7.1"
    assert [(c["method"], c["url"]) for c in calls] == [("GET", url), ("PATCH", url)]
    assert calls[0]["json"] is None
    assert calls[1]["json"] == {
        "status": "completed",
        "lastMergeSourceCommit": commit,
        "completionOptions": {"mergeStrategy": "squash", "deleteSourceBranch": True},
    }


async def test_get_latest_build_queries_the_definition_and_branch():
    client, calls = mount(reply=[(200, {"value": [{"id": 7}]})])
    assert await client.get_latest_build("42", "main") == {"id": 7}
    assert calls[0]["url"] == (
        f"{ORG}/acme/_apis/build/builds?definitions=42&branchName=refs/heads/main"
        "&$top=1&api-version=7.1"
    )
    client, _ = mount(reply=[(200, {"value": []})])
    assert await client.get_latest_build("42", "main") is None


async def test_any_4xx_5xx_raises_coding_agent_error_naming_the_status_and_capped_body():
    client, _ = mount(reply=[(400, {"message": "x" * 600})])
    with pytest.raises(CodingAgentError, match="Azure DevOps API error 400") as exc:
        await client.list_repositories()
    assert len(str(exc.value)) < 560  # the body rides capped at 500 chars
