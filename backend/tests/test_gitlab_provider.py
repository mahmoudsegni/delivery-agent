"""Pure mapping + plumbing tests for the GitLab Issues provider.

No network, no fixtures: crafted REST v4 JSON into the mapper, and a
``FakeGitLab`` that replaces ``_request`` with canned ``(method, path, status,
json_body, headers)`` replies. The label grammar is the GitHub one, so these
pin what differs: ``iid``, milestones with real dates, ``weight``,
plain-string labels and the ``x-next-page`` header.
"""

import asyncio
import types
from datetime import date, datetime, timezone

import httpx
import pytest

from app.integrations import gitlab_task_provider as gl
from app.integrations.factory import get_task_provider
from app.integrations.gitlab_task_provider import GitLabTaskProvider
from app.integrations.task_provider import (
    ExternalTaskCreate,
    ExternalTaskUpdate,
    RateLimitError,
    ReadOnlyProviderError,
    TaskProviderTimeoutError,
)

P = GitLabTaskProvider(url="https://gitlab.example.com/", project="acme/payments", token="glpat-x")
ISSUES = "/projects/acme%2Fpayments/issues"


def issue(**over):
    base = {
        "iid": 42,
        "title": "Fix checkout",
        "state": "opened",
        "labels": [],
        "description": "desc",
        "assignees": [],
        "assignee": None,
        "milestone": None,
        "updated_at": "2026-11-15T09:00:00.000Z",
        "created_at": "2026-11-01T08:00:00.000Z",
        "closed_at": None,
    }
    base.update(over)
    return base


class FakeGitLab(GitLabTaskProvider):
    """Records calls, replays (method, path, status, json_body[, headers]) — no network."""

    def __init__(self, responses, project="acme/payments"):
        super().__init__(url="https://gitlab.example.com", project=project, token="glpat-x")
        self.responses = list(responses)
        self.calls = []

    async def _request(self, method, path, **kwargs):
        self.calls.append((method, path, kwargs.get("params")))
        want_method, want_path, code, body, *rest = self.responses.pop(0)
        assert (method, path) == (want_method, want_path), (
            f"expected {want_method} {want_path}, got {method} {path}"
        )
        headers = rest[0] if rest else {}
        return httpx.Response(
            code, json=body, headers=headers, request=httpx.Request(method, path)
        )


def mocked(monkeypatch, handler):
    """Route the REAL ``_client`` (its headers included) through a MockTransport."""
    real_client = GitLabTaskProvider._client

    def client(self):
        c = real_client(self)
        c._transport = httpx.MockTransport(handler)
        return c

    monkeypatch.setattr(GitLabTaskProvider, "_client", client)


async def _no_sleep(_):
    pass


def no_backoff(monkeypatch):
    monkeypatch.setattr(gl, "asyncio", types.SimpleNamespace(sleep=_no_sleep))


# -- mapper ---------------------------------------------------------------


def test_plain_open_issue_is_todo():
    t = P._map_issue(issue())
    assert t.status == "todo" and t.external_id == "42" and t.external_state == "opened"
    assert t.work_item_type == "Issue" and t.priority == "medium"
    assert t.project_name == "payments" and t.description == "desc"
    assert t.story_points is None and t.estimated_hours is None and t.tags is None
    assert t.sprint_name is None and t.iteration_path is None


def test_closed_is_done_regardless_of_labels():
    t = P._map_issue(
        issue(state="closed", labels=["board:review"], closed_at="2026-11-14T10:00:00.000Z")
    )
    assert t.status == "done" and t.external_state == "closed"
    assert t.state_changed_at == datetime(2026, 11, 14, 10, tzinfo=timezone.utc)
    assert t.external_changed_at.day == 15


def test_status_label_grammar():
    assert P._map_issue(issue(labels=["board:backlog"])).status == "backlog"
    assert P._map_issue(issue(labels=["board:in-progress"])).status == "in_progress"
    assert P._map_issue(issue(labels=["Board:Review"])).status == "review"
    assert P._map_issue(issue(labels=["board:review", "board:backlog"])).status == "backlog"  # table order


def test_priority_type_and_estimate_labels():
    t = P._map_issue(issue(labels=["Priority:HIGH", "bug", "estimate:8h"]))
    assert t.priority == "high" and t.work_item_type == "Bug" and t.estimated_hours == 8
    assert P._map_issue(issue(labels=["type:bug"])).work_item_type == "Bug"
    assert P._map_issue(issue(labels=["type::bug"])).work_item_type == "Bug"
    assert P._map_issue(issue(labels=["priority:low", "priority:critical"])).priority == "critical"


def test_weight_and_time_estimate():
    t = P._map_issue(issue(weight=5, time_stats={"time_estimate": 14400}))
    assert t.story_points == 5 and t.estimated_hours == 4
    assert P._map_issue(issue(time_stats={"time_estimate": 14400}, labels=["estimate:3h"])).estimated_hours == 3
    assert P._map_issue(issue(time_stats={"time_estimate": 1800})).estimated_hours is None
    assert P._map_issue(issue()).story_points is None  # Free tier: no weight


def test_bad_estimate_label_is_ignored():
    assert P._map_issue(issue(labels=["estimate:soon", "estimate:h", "estimate:12"])).estimated_hours is None


def test_milestone_becomes_a_sprint_with_real_dates():
    t = P._map_issue(
        issue(milestone={"iid": 3, "title": "Sprint 15", "start_date": "2026-11-02", "due_date": "2026-11-13"})
    )
    assert t.sprint_name == "Sprint 15" and t.iteration_path == "gl:acme/payments#3"

    p = FakeGitLab(
        [
            (
                "GET",
                "/projects/acme%2Fpayments/milestones",
                200,
                [
                    {"iid": 3, "title": "Sprint 15", "start_date": "2026-11-02", "due_date": "2026-11-13"},
                    {"iid": 2, "title": "Sprint 14", "start_date": None, "due_date": "2026-10-30"},
                    {"iid": 1, "title": "Sprint 13", "start_date": "soon", "due_date": None},
                ],
            )
        ]
    )
    sprints = asyncio.run(p.list_sprints())
    assert sprints[0].name == "Sprint 15" and sprints[0].path == "gl:acme/payments#3"
    assert sprints[0].start_date == date(2026, 11, 2) and sprints[0].end_date == date(2026, 11, 13)
    assert sprints[1].start_date is None and sprints[1].end_date == date(2026, 10, 30)
    assert sprints[2].start_date is None  # a malformed date is missing, not a crash
    # No state filter: velocity needs the closed sprints too.
    assert p.calls == [("GET", "/projects/acme%2Fpayments/milestones", {"per_page": 100})]


def test_assignee_identity_is_stable():
    t = P._map_issue(issue(assignees=[{"id": 7, "username": "sarah", "name": "Sarah Chen"}]))
    assert t.assignee_name == "Sarah Chen" and t.assignee_external_id == "7"
    t = P._map_issue(issue(assignee={"id": 8, "username": "omar"}))
    assert t.assignee_name == "omar" and t.assignee_external_id == "8"
    assert P._map_issue(issue()).assignee_name is None


def test_dates_are_carried():
    t = P._map_issue(issue(labels=["board:review", "needs::review"], created_at="bad"))
    assert t.external_created_at is None and t.external_changed_at.day == 15
    assert t.state_changed_at.day == 15  # open: falls back to updated_at
    assert t.tags == "board:review,needs::review"


def test_project_must_be_path_or_numeric_id():
    with pytest.raises(ValueError, match="group/project"):
        GitLabTaskProvider(url="https://gitlab.example.com", project="payments", token="t")
    assert P.base_url == "https://gitlab.example.com/api/v4"
    assert GitLabTaskProvider(url="https://gitlab.example.com", project="1234", token="t")._project == "1234"


# -- reads ----------------------------------------------------------------


def test_list_tasks_walks_pages():
    p = FakeGitLab(
        [
            ("GET", ISSUES, 200, [issue(iid=1), issue(iid=2)], {"x-next-page": "2"}),
            ("GET", ISSUES, 200, [issue(iid=3)]),
        ]
    )
    first = asyncio.run(p.list_tasks(page=1, page_size=2))
    assert first.has_more is True and first.total == 2
    second = asyncio.run(p.list_tasks(page=2, page_size=2))
    assert second.has_more is False and second.total == 1 and second.items[0].external_id == "3"
    assert p.calls[0][2] == {
        "state": "all", "scope": "all", "order_by": "updated_at", "sort": "desc", "page": 1, "per_page": 2,
    }
    assert p.calls[1][2]["page"] == 2


def test_sync_tasks_uses_gitlabs_maximum_page():
    p = FakeGitLab(
        [
            ("GET", ISSUES, 200, [issue(iid=i) for i in range(100)], {"x-next-page": "2"}),
            ("GET", ISSUES, 200, [issue(iid=i) for i in range(3)]),
        ]
    )
    tasks = asyncio.run(p.sync_tasks())
    assert len(tasks) == 103
    assert [c[2]["per_page"] for c in p.calls] == [100, 100]


def test_a_full_page_with_no_header_asks_once_more():
    p = FakeGitLab([("GET", ISSUES, 200, [issue(iid=1), issue(iid=2)]), ("GET", ISSUES, 200, [])])
    assert asyncio.run(p.list_tasks(page=1, page_size=2)).has_more is True
    assert asyncio.run(p.list_tasks(page=2, page_size=2)).has_more is False


def test_next_page_header_wins_over_a_short_page():
    p = FakeGitLab([("GET", ISSUES, 200, [issue(iid=1)], {"x-next-page": "2"}), ("GET", ISSUES, 200, [])])
    assert asyncio.run(p.list_tasks(page=1, page_size=2)).has_more is True
    assert asyncio.run(p.list_tasks(page=2, page_size=2)).has_more is False


def test_namespaced_project_is_url_encoded():
    p = FakeGitLab([("GET", f"{ISSUES}/42", 200, issue())])
    assert asyncio.run(p.get_task("42")).external_id == "42"
    n = FakeGitLab([("GET", "/projects/1234/issues/42", 404, {"message": "404 Not found"})], project="1234")
    assert asyncio.run(n.get_task("42")) is None
    assert n.calls[0][1] == "/projects/1234/issues/42"


def test_team_members_include_inherited():
    p = FakeGitLab(
        [
            (
                "GET",
                "/projects/acme%2Fpayments/members/all",
                200,
                [{"id": 7, "username": "sarah", "name": "Sarah Chen", "email": ""}, {"id": 9, "username": "omar", "name": "Omar", "email": "o@x.io"}],
            )
        ]
    )
    members = asyncio.run(p.list_team_members())
    assert members[0].external_id == "7" and members[0].unique_name == "sarah" and members[0].email is None
    assert members[1].email == "o@x.io"
    assert p.calls[0][2] == {"per_page": 100}
    forbidden = FakeGitLab([("GET", "/projects/acme%2Fpayments/members/all", 403, {"message": "forbidden"})])
    assert asyncio.run(forbidden.list_team_members()) == []


def test_writes_are_refused_before_any_io():
    p = FakeGitLab([])
    with pytest.raises(ReadOnlyProviderError, match="read-only"):
        asyncio.run(p.create_task(ExternalTaskCreate(title="x")))
    with pytest.raises(ReadOnlyProviderError, match="read-only"):
        asyncio.run(p.update_task("42", ExternalTaskUpdate(title="y")))
    assert p.calls == []


# -- plumbing (the real _request over a mock transport) ---------------------


def test_rate_limit_raises_with_retry_after(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(429, headers={"Retry-After": "30"}, request=request)

    mocked(monkeypatch, handler)
    with pytest.raises(RateLimitError) as exc:
        asyncio.run(P.list_tasks())
    assert exc.value.retry_after == 30
    assert seen[0].headers["PRIVATE-TOKEN"] == "glpat-x"
    assert str(seen[0].url).startswith("https://gitlab.example.com/api/v4" + ISSUES)

    mocked(monkeypatch, lambda r: httpx.Response(429, headers={"Retry-After": "soon"}, request=r))
    with pytest.raises(RateLimitError) as exc:
        asyncio.run(P.list_tasks())
    assert exc.value.retry_after == 60


def test_timeout_maps_to_provider_error(monkeypatch):
    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)

    mocked(monkeypatch, handler)
    with pytest.raises(TaskProviderTimeoutError):
        asyncio.run(P.list_tasks())


def test_5xx_retries_once(monkeypatch):
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(503, request=request)
        return httpx.Response(200, json=[issue(iid=1)], request=request)

    mocked(monkeypatch, handler)
    no_backoff(monkeypatch)
    assert asyncio.run(P.list_tasks()).items[0].external_id == "1"
    assert len(calls) == 2

    mocked(monkeypatch, lambda r: httpx.Response(502, request=r))
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(P.list_tasks())  # two tries, then the 502 surfaces


# -- factory --------------------------------------------------------------


def test_factory_picks_gitlab(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "integration_provider", "gitlab")
    monkeypatch.setattr(settings, "gitlab_url", "https://gitlab.example.com/")
    monkeypatch.setattr(settings, "gitlab_project", "acme/payments")
    monkeypatch.setattr(settings, "gitlab_token", "glpat-x")
    provider = get_task_provider()
    assert isinstance(provider, GitLabTaskProvider)
    assert provider.base_url == "https://gitlab.example.com/api/v4"
    assert provider.token == "glpat-x" and provider.project == "acme/payments"
