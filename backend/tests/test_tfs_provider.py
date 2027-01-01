"""Pure tests for the Azure DevOps / TFS TaskProvider (issue #208) — its first direct test.

test_tfs_created_date pins two mapper facts and test_tracker_moves the sprint
move; the rest of the module had none. No network, no DB: ``httpx.MockTransport``
records every call (method, URL, JSON body, the Basic auth header, the read
timeout, the content type) and answers a queued ``(status, body)`` pair — or
raises the queued exception (a timeout).
"""

import base64
import json
import logging
from datetime import date, datetime, timezone

import httpx
import pytest

from app.integrations import tfs_task_provider as mod
from app.integrations.task_provider import (
    ExternalTaskCreate,
    ExternalTaskUpdate,
    RateLimitError,
    ReadOnlyProviderError,
    TaskProviderTimeoutError,
)
from app.integrations.tfs_task_provider import DEFAULT_SYNC_TYPES, FETCH_FIELDS, TFSTaskProvider

ORG = "https://dev.azure.com/northwind"
AUTH = "Basic " + base64.b64encode(b":pat").decode()
WIQL = f"{ORG}/Storefront/_apis/wit/wiql?api-version=7.1"
BATCH = f"{ORG}/_apis/wit/workitemsbatch?api-version=7.1"
PATCH_TYPE = "application/json-patch+json"


def mount(*, reply=None, status=200, **kwargs):
    """A provider on a recording transport answering queued ``(status, body)``.

    The provider is built with ``ORG + "/"`` so the trailing-slash rule is pinned.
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
                "type": request.headers.get("Content-Type"),
                "read_timeout": request.extensions["timeout"]["read"],
            }
        )
        item = queued.pop(0) if queued else (status, {})
        if isinstance(item, Exception):
            raise item
        code, body = item
        return httpx.Response(code, json=body)

    transport = httpx.MockTransport(handler)
    provider = TFSTaskProvider(ORG + "/", "Storefront", "pat", transport=transport, **kwargs)
    return provider, calls


def wi(id, **fields):
    """A work item as the batch API returns it."""
    return {"id": id, "fields": {"System.Title": f"Item {id}", **fields}}


def ids(*values):
    return {"workItems": [{"id": v} for v in values]}


@pytest.fixture(autouse=True)
def _fresh_unmapped_states():
    mod._UNMAPPED_STATES_SEEN.clear()
    yield
    mod._UNMAPPED_STATES_SEEN.clear()


# --- construction ---------------------------------------------------------------


def test_construction_strips_the_urls_and_paths_and_carries_the_pat_as_basic_auth():
    p = TFSTaskProvider(ORG + "/", "Storefront", "pat", area_path="  Storefront\\App ")
    assert p.org_url == ORG and p.area_path == "Storefront\\App"
    assert p._auth_header == AUTH  # base64(":" + pat) — the user name is empty
    assert (p.api_version, p.max_items, p.read_only, p.timeout) == ("7.1", 0, False, 30.0)
    assert p.sync_types == DEFAULT_SYNC_TYPES
    assert TFSTaskProvider(ORG, "P", "t", sync_types=("Task",)).sync_types == ("Task",)


# --- state and item mapping -----------------------------------------------------


def test_map_state_is_case_and_space_insensitive():
    m = TFSTaskProvider._map_state
    assert [m(s) for s in ("Committed", " DONE ", "ready", "Resolved", "Removed")] == [
        "in_progress",
        "done",
        "todo",
        "review",
        "done",
    ]


def test_map_state_defaults_an_unknown_state_to_backlog_and_warns_once_per_process(caplog):
    m = TFSTaskProvider._map_state
    with caplog.at_level(logging.WARNING, logger="app.integrations.tfs_task_provider"):
        assert m("Waiting For Approval") == "backlog"
        assert m("waiting for approval") == "backlog"  # the same key: no second warning
        assert m("In Review") == "backlog"
        assert m("") == "backlog" and m(None) == "backlog"  # nothing to add: no warning
    warnings = [r for r in caplog.records if "Unmapped Azure DevOps state" in r.getMessage()]
    assert [r.args[0] for r in warnings] == ["Waiting For Approval", "In Review"]
    assert mod._UNMAPPED_STATES_SEEN == {"waiting for approval", "in review"}


def test_to_external_reads_both_point_fields_the_hours_and_both_assignee_shapes():
    t = TFSTaskProvider._to_external(
        wi(
            4120,
            **{
                "System.AssignedTo": {"displayName": "Jon Klein", "id": "guid-1"},
                "Microsoft.VSTS.Scheduling.StoryPoints": 5,
                "Microsoft.VSTS.Scheduling.OriginalEstimate": 2.6,
                "Microsoft.VSTS.Common.Priority": 1,
                "System.IterationPath": "Storefront\\Sprint 24",
                "System.AreaPath": "Storefront\\App\\Checkout",
                "System.WorkItemType": "Bug",
                "System.State": "Committed",
            },
        )
    )
    assert (t.external_id, t.title) == ("4120", "Item 4120")
    assert (t.assignee_name, t.assignee_external_id) == ("Jon Klein", "guid-1")
    assert (t.story_points, t.estimated_hours) == (5, 3)
    assert (t.priority, t.status, t.external_state) == ("critical", "in_progress", "Committed")
    assert (t.sprint_name, t.iteration_path) == ("Sprint 24", "Storefront\\Sprint 24")
    assert (t.area_path, t.project_name, t.work_item_type) == (
        "Storefront\\App\\Checkout",
        "Checkout",
        "Bug",
    )
    # Scrum: Effort stands in for points; a string assignee carries no id; an
    # unknown priority reads medium; a two-part area path has no project.
    t = TFSTaskProvider._to_external(
        wi(
            1,
            **{
                "System.AssignedTo": "northwind\\jklein",
                "Microsoft.VSTS.Scheduling.Effort": 3,
                "Microsoft.VSTS.Common.Priority": 99,
                "System.AreaPath": "Storefront\\App",
            },
        )
    )
    assert (t.story_points, t.assignee_name, t.assignee_external_id) == (
        3,
        "northwind\\jklein",
        None,
    )
    assert (t.priority, t.project_name, t.status, t.work_item_type) == (
        "medium",
        None,
        "backlog",
        None,
    )


def test_to_external_clamps_the_title_truncates_tags_and_falls_back_to_repro_steps(caplog):
    tags = "a; b;" * 120
    t = TFSTaskProvider._to_external(
        wi(
            7,
            **{
                "System.Title": "x" * 300,
                "System.Tags": tags,
                "Microsoft.VSTS.TCM.ReproSteps": "<p>Click save</p>",
                "Custom.WhyOnHold": "<div>Waiting on&nbsp;legal<br>review</div>",
                "System.State": "On Hold",
                "System.ChangedDate": "2026-08-02T10:00:00Z",
                "System.CreatedDate": "junk",
            },
        )
    )
    assert len(t.title) == 255 and t.tags == tags[:500]
    # the description is carried raw — reports strip it; ReproSteps stands in
    assert (t.description, t.hold_reason) == ("<p>Click save</p>", "Waiting on legal\nreview")
    assert (t.status, t.external_state) == ("in_progress", "On Hold")
    assert t.external_changed_at == datetime(2026, 8, 2, 10, tzinfo=timezone.utc)
    assert (t.state_changed_at, t.external_created_at) == (None, None)  # junk parses to nothing
    assert [r.getMessage() for r in caplog.records if "title of" in r.getMessage()] == [
        "Work item 7: title of 300 chars truncated to 255"
    ]


def test_to_external_prefers_the_description_and_reads_the_state_change_date():
    t = TFSTaskProvider._to_external(
        wi(
            9,
            **{
                "System.Description": "<p>Body</p>",
                "Microsoft.VSTS.TCM.ReproSteps": "<p>Repro</p>",
                "System.State": "Done",
                "Microsoft.VSTS.Common.StateChangeDate": "2026-08-05T00:00:00Z",
                "Microsoft.VSTS.Common.AcceptanceCriteria": "AC",
            },
        )
    )
    assert (t.description, t.acceptance_criteria, t.status) == ("<p>Body</p>", "AC", "done")
    assert t.state_changed_at == datetime(2026, 8, 5, tzinfo=timezone.utc)


def test_the_html_and_date_helpers():
    assert mod._plain_text("<p>a<br>b</p> &amp; c<div></div>") == "a\nb\n& c"
    assert mod._plain_text(None) is None and mod._plain_text("<p>   </p>") is None
    assert mod._plain_text("word " * 300, limit=10) == "word word "
    assert mod._iso_date("2026-08-02T00:00:00Z") == date(2026, 8, 2)
    assert mod._iso_date("2026-08-02") == date(2026, 8, 2)
    assert mod._iso_date("x") is None and mod._iso_date(None) is None
    assert mod._iso_datetime("2026-08-02T01:02:03Z").tzinfo is not None
    assert mod._iso_datetime("x") is None


# --- the write document ---------------------------------------------------------


def test_patch_ops_orders_the_fields_and_only_carries_what_is_set():
    p = TFSTaskProvider(ORG, "Storefront", "pat", work_item_type="User Story")
    ops = p._patch_ops(
        ExternalTaskCreate(
            title="T",
            description="D",
            acceptance_criteria="AC",
            status="done",
            priority="high",
            assignee_name="Jon",
            story_points=3,
        ),
        "Storefront\\Sprint 24",
    )
    assert ops == [
        {"op": "add", "path": "/fields/System.Title", "value": "T"},
        {"op": "add", "path": "/fields/System.Description", "value": "D"},
        {"op": "add", "path": "/fields/Microsoft.VSTS.Common.AcceptanceCriteria", "value": "AC"},
        {"op": "add", "path": "/fields/System.State", "value": "Done"},
        {"op": "add", "path": "/fields/Microsoft.VSTS.Common.Priority", "value": 2},
        {"op": "add", "path": "/fields/System.AssignedTo", "value": "Jon"},
        {"op": "add", "path": "/fields/Microsoft.VSTS.Scheduling.StoryPoints", "value": 3},
        {"op": "add", "path": "/fields/System.IterationPath", "value": "Storefront\\Sprint 24"},
    ]
    # A Task carries no AcceptanceCriteria field — writing it rejects the whole patch;
    # a create always carries its default State and Priority.
    task_type = TFSTaskProvider(ORG, "P", "t")
    assert task_type._patch_ops(ExternalTaskCreate(title="T", acceptance_criteria="AC")) == [
        {"op": "add", "path": "/fields/System.Title", "value": "T"},
        {"op": "add", "path": "/fields/System.State", "value": "New"},
        {"op": "add", "path": "/fields/Microsoft.VSTS.Common.Priority", "value": 3},
    ]
    assert p._patch_ops(ExternalTaskUpdate(status="done")) == [
        {"op": "add", "path": "/fields/System.State", "value": "Done"}
    ]
    assert p._patch_ops(ExternalTaskUpdate()) == []


def test_guard_write_names_the_operation_and_the_setting():
    p = TFSTaskProvider(ORG, "P", "t", read_only=True)
    with pytest.raises(
        ReadOnlyProviderError, match=r"update_task blocked.*PUSH_ENABLED=true.*northwind"
    ):
        p._guard_write("update_task")


# --- reads ----------------------------------------------------------------------


async def test_query_ids_posts_the_wiql_with_its_three_scopes_and_caps_the_newest_first():
    p, calls = mount(
        reply=[(200, ids(3, 2, 1))],
        area_path="Storefront\\App's",
        sync_types=("Task", "Bug"),
        max_items=2,
    )
    async with p._client() as client:
        assert await p._query_ids(client) == [3, 2]  # newest-changed first: the cap keeps those
    assert calls[0]["url"] == WIQL and calls[0]["method"] == "POST"
    assert calls[0]["json"] == {
        "query": (
            "SELECT [System.Id] FROM WorkItems "
            "WHERE [System.TeamProject] = 'Storefront' "
            "AND [System.AreaPath] UNDER 'Storefront\\App''s' "
            "AND [System.WorkItemType] IN ('Task', 'Bug') "
            "AND [System.State] <> 'Removed' "
            "ORDER BY [System.ChangedDate] DESC"
        )
    }
    assert (calls[0]["auth"], calls[0]["read_timeout"]) == (AUTH, 30.0)
    # Defaults: no area clause, every sync type, no cap.
    p, calls = mount(reply=[(200, ids(1))], timeout=5.0)
    async with p._client() as client:
        assert await p._query_ids(client) == [1]
    q = calls[0]["json"]["query"]
    assert "[System.AreaPath]" not in q and "'Product Backlog Item', 'Task', 'Bug'" in q
    assert calls[0]["read_timeout"] == 5.0
    p, _ = mount(reply=[httpx.ReadTimeout("slow")])
    async with p._client() as client:
        with pytest.raises(TaskProviderTimeoutError, match="WIQL query timed out"):
            await p._query_ids(client)


async def test_fetch_batch_posts_the_ids_with_the_fetch_fields_and_skips_an_empty_page():
    p, calls = mount(reply=[(200, {"value": [wi(1), wi(2)]})])
    async with p._client() as client:
        assert [t.external_id for t in await p._fetch_batch(client, [1, 2])] == ["1", "2"]
        assert await p._fetch_batch(client, []) == []
    assert calls == [
        {
            "method": "POST",
            "url": BATCH,
            "json": {"ids": [1, 2], "fields": FETCH_FIELDS},
            "auth": AUTH,
            "type": "application/json",
            "read_timeout": 30.0,
        }
    ]
    p, _ = mount(reply=[httpx.ReadTimeout("slow")])
    async with p._client() as client:
        with pytest.raises(TaskProviderTimeoutError, match="Work item batch fetch timed out"):
            await p._fetch_batch(client, [1])


async def test_list_tasks_slices_the_id_list_and_reports_total_and_has_more():
    p, calls = mount(reply=[(200, ids(1, 2, 3, 4, 5)), (200, {"value": [wi(3), wi(4)]})])
    page = await p.list_tasks(page=2, page_size=2)
    assert [t.external_id for t in page.items] == ["3", "4"]
    assert (page.total, page.page, page.page_size, page.has_more) == (5, 2, 2, True)
    assert calls[1]["json"]["ids"] == [3, 4]
    p, _ = mount(reply=[(200, ids(1, 2, 3, 4, 5)), (200, {"value": []})])
    assert (await p.list_tasks(page=1, page_size=5)).has_more is False  # the end IS the total
    p, calls = mount(reply=[(200, ids(1, 2, 3, 4, 5)), (200, {"value": []})], max_items=3)
    page = await p.list_tasks(page=1, page_size=50)
    assert (page.total, calls[1]["json"]["ids"]) == (3, [1, 2, 3])


async def test_get_task_maps_404_to_none_and_a_timeout_to_the_provider_error():
    p, calls = mount(reply=[(200, wi(7, **{"System.State": "Done"}))])
    t = await p.get_task("7")
    assert (t.external_id, t.status) == ("7", "done")
    assert (
        calls[0]["url"]
        == f"{ORG}/_apis/wit/workitems/7?fields={','.join(FETCH_FIELDS)}&api-version=7.1"
    )
    p, _ = mount(status=404)
    assert await p.get_task("8") is None
    p, _ = mount(reply=[httpx.ReadTimeout("slow")])
    with pytest.raises(TaskProviderTimeoutError, match="get_task timed out"):
        await p.get_task("8")


async def test_sync_tasks_chunks_the_ids_into_batches_of_200():
    p, calls = mount(
        reply=[(200, ids(*range(1, 451)))] + [(200, {"value": [wi(i)]}) for i in (1, 201, 401)]
    )
    tasks = await p.sync_tasks()
    assert [t.external_id for t in tasks] == ["1", "201", "401"]
    assert [c["json"]["ids"] for c in calls[1:]] == [
        list(range(1, 201)),
        list(range(201, 401)),
        list(range(401, 451)),
    ]


async def test_list_sprints_flattens_the_classification_tree_to_its_leaves():
    tree = {
        "name": "Storefront",
        "children": [
            {
                "name": "Sprint 23",
                "attributes": {
                    "startDate": "2026-11-20T00:00:00Z",
                    "finishDate": "2026-12-03T00:00:00Z",
                },
            },
            {
                "name": "Releases",
                "children": [
                    {
                        "name": "Sprint 24",
                        "attributes": {"startDate": "2026-12-04T00:00:00Z", "finishDate": "junk"},
                    },
                    {"name": "Later"},
                ],
            },
        ],
    }
    p, calls = mount(reply=[(200, tree)])
    sprints = await p.list_sprints()
    assert [(s.name, s.path) for s in sprints] == [
        ("Sprint 23", "Storefront\\Sprint 23"),
        ("Sprint 24", "Storefront\\Releases\\Sprint 24"),
        ("Later", "Storefront\\Releases\\Later"),
    ]
    assert (sprints[0].start_date, sprints[0].end_date) == (date(2026, 11, 20), date(2026, 12, 3))
    assert sprints[1].end_date is None and sprints[2].start_date is None
    assert (
        calls[0]["url"]
        == f"{ORG}/Storefront/_apis/wit/classificationnodes/iterations?$depth=5&api-version=7.1"
    )


# --- writes ---------------------------------------------------------------------


async def test_create_task_refuses_when_read_only_then_posts_the_patch_document():
    p, calls = mount(read_only=True)
    with pytest.raises(ReadOnlyProviderError, match="create_task blocked"):
        await p.create_task(ExternalTaskCreate(title="T"))
    assert calls == []
    p, calls = mount(reply=[(200, wi(99, **{"System.State": "New"}))], work_item_type="Bug")
    t = await p.create_task(ExternalTaskCreate(title="T", priority="high"))
    assert (t.external_id, t.status) == ("99", "backlog")
    assert calls == [
        {
            "method": "POST",
            "url": f"{ORG}/Storefront/_apis/wit/workitems/$Bug?api-version=7.1",
            "json": [
                {"op": "add", "path": "/fields/System.Title", "value": "T"},
                {"op": "add", "path": "/fields/System.State", "value": "New"},
                {"op": "add", "path": "/fields/Microsoft.VSTS.Common.Priority", "value": 2},
            ],
            "auth": AUTH,
            "type": PATCH_TYPE,
            "read_timeout": 30.0,
        }
    ]
    p, _ = mount(reply=[httpx.ReadTimeout("slow")])
    with pytest.raises(TaskProviderTimeoutError, match="create_task timed out"):
        await p.create_task(ExternalTaskCreate(title="T"))


async def test_update_task_patches_the_item_with_its_new_state_and_points():
    p, calls = mount(reply=[httpx.ReadTimeout("slow")])
    with pytest.raises(TaskProviderTimeoutError, match="update_task timed out"):
        await p.update_task("4120", ExternalTaskUpdate(status="done", story_points=3))
    assert calls[0]["method"] == "PATCH"
    assert calls[0]["url"] == f"{ORG}/_apis/wit/workitems/4120?api-version=7.1"
    assert calls[0]["json"] == [
        {"op": "add", "path": "/fields/System.State", "value": "Done"},
        {"op": "add", "path": "/fields/Microsoft.VSTS.Scheduling.StoryPoints", "value": 3},
    ]
    assert (calls[0]["type"], calls[0]["auth"]) == (PATCH_TYPE, AUTH)
    p, _ = mount(reply=[(200, wi(4120, **{"System.State": "Done"}))])
    assert (await p.update_task("4120", ExternalTaskUpdate(status="done"))).status == "done"


# --- errors ---------------------------------------------------------------------


@pytest.mark.parametrize("header, expected", [("120", 120), ("0", 1), ("-5", 1), (None, 60)])
def test_raise_for_status_maps_429_to_the_rate_limit_error(header, expected):
    resp = httpx.Response(429, headers={"Retry-After": header} if header is not None else {})
    with pytest.raises(RateLimitError, match="rate limit") as info:
        TFSTaskProvider._raise_for_status(resp)
    assert info.value.retry_after == expected


@pytest.mark.parametrize("header", ["Fri, 31 Dec 2027 23:59:59 GMT", "soon"])
def test_raise_for_status_falls_back_to_60_when_retry_after_is_not_a_plain_number(header):
    # HTTP allows a date here; int() used to raise a bare ValueError where the
    # Jira / Linear providers fall back to 60.
    resp = httpx.Response(429, headers={"Retry-After": header})
    with pytest.raises(RateLimitError) as info:
        TFSTaskProvider._raise_for_status(resp)
    assert info.value.retry_after == 60


def test_raise_for_status_raises_a_runtime_error_for_every_other_4xx_5xx_and_nothing_below():
    for code in (400, 401, 404, 500):
        with pytest.raises(RuntimeError, match=f"Azure DevOps API error {code}: x") as info:
            TFSTaskProvider._raise_for_status(httpx.Response(code, text="x" * 600))
        assert str(info.value).endswith("x" * 500) and "x" * 501 not in str(info.value)
    assert TFSTaskProvider._raise_for_status(httpx.Response(200, text="ok")) is None
    assert TFSTaskProvider._raise_for_status(httpx.Response(201)) is None
