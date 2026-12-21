"""Pure predicate tests for the agent analysis helpers.

No DB: the ``Task`` model constructs without a session and every helper here
is a plain function of the row's fields.
"""

from app.config import settings
from app.models.task import Task
from app.services.agent_analysis_service import (
    _is_on_hold,
    _is_plannable,
    _is_tagged_blocked,
    item_ref,
    work_item_url,
)


def task(**over):
    return Task(id="0123456789abcdef", **over)


def test_on_hold_is_case_and_whitespace_insensitive():
    assert _is_on_hold(task(external_state="On Hold"))
    assert _is_on_hold(task(external_state=" on hold "))
    assert not _is_on_hold(task())
    assert not _is_on_hold(task(external_state="Active"))


def test_blocked_is_a_tag_substring():
    assert _is_tagged_blocked(task(tags="Retail;Blocked;Q4"))
    assert not _is_tagged_blocked(task())


def test_plannable_types():
    assert _is_plannable(task())  # local task: no type
    assert _is_plannable(task(work_item_type="Bug"))
    assert _is_plannable(task(work_item_type="User Story"))
    assert not _is_plannable(task(work_item_type="Feature"))


def test_item_ref_prefers_external_id():
    assert item_ref(task(external_id="4118")) == "#4118"
    assert item_ref(task()) == "#01234567"


def test_work_item_url_needs_configured_tfs(monkeypatch):
    t = task(external_id="4118")
    monkeypatch.setattr(settings, "tfs_url", "")
    assert work_item_url(t) is None
    monkeypatch.setattr(settings, "tfs_url", "https://tfs/Northwind")
    monkeypatch.setattr(settings, "tfs_project", "Retail Platform")
    assert work_item_url(t) == "https://tfs/Northwind/Retail%20Platform/_workitems/edit/4118"


def test_gitlab_rows_link_to_the_issue(monkeypatch):
    t = task(external_id="42", source="gitlab")
    monkeypatch.setattr(settings, "tfs_url", "")
    monkeypatch.setattr(settings, "gitlab_url", "https://gitlab.example.com/")
    assert work_item_url(t) is None  # no project configured
    monkeypatch.setattr(settings, "gitlab_project", "acme/payments")
    assert work_item_url(t) == "https://gitlab.example.com/acme/payments/-/issues/42"
    assert work_item_url(task(source="gitlab")) is None  # no external id
    assert work_item_url(task(external_id="42", source="tfs")) is None  # not GitLab's row
