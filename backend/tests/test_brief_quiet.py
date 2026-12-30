"""The morning brief's quiet gate (#193's named cut): nothing done, decided,
pending, out or dispatched since yesterday means the push is withheld while the
row is still written — the Briefs page keeps the day, the chat stays quiet.

Pure: a snapshot dict for the rule, ``FakeDB`` for ``generate``'s flag, and
``create_task_session`` / ``BriefService.generate`` / ``push_text`` replaced
for the task.
"""

from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import date
from types import SimpleNamespace

import pytest

from app.services.brief_service import BriefService
from app.tasks import brief_tasks
from test_release_notes import FakeDB

QUIET = {
    "streams": [],
    "active_sprint": {"name": "Sprint 2404", "days_remaining": 6},
    "completed_last_day": [],
    "ai_workforce": {"runs_today": 0, "merged": 12},  # standing totals are not news
    "latest_standup": None,
    "pending_proposals": {"counts": {}, "over_24h": 0, "oldest_hours": None, "oldest": []},
    "decided_last_day": [],
    "scope_creep": {"unplanned_share": 0},
    "time_off": {"out_today": []},
}


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("completed_last_day",), [{"title": "Login"}]),
        (("decided_last_day",), [{"type": "sprint_plan"}]),
        (("pending_proposals", "counts"), {"blocker": 1}),
        (("time_off", "out_today"), [{"name": "Dana"}]),
        (("ai_workforce", "runs_today"), 2),
    ],
)
def test_one_fact_is_news(path, value):
    snapshot = deepcopy(QUIET)  # the rule reads nested dicts — never share them
    node = snapshot
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    assert BriefService.quiet_morning(snapshot) is False


def test_nothing_happened_is_quiet():
    assert BriefService.quiet_morning(QUIET) is True
    assert BriefService.quiet_morning({}) is True  # a missing key is no news


@pytest.mark.parametrize(
    ("snapshot", "quiet"),
    [(QUIET, True), ({**QUIET, "completed_last_day": [{"title": "Login"}]}, False)],
)
async def test_generate_records_the_flag_beside_the_narrative(monkeypatch, snapshot, quiet):
    async def no_brief(self, on_date):
        return None

    async def take_snapshot(self):
        return snapshot

    async def llm(prompt, system, feature=""):
        return {"headline": "All quiet", "narrative": "Nothing moved."}

    monkeypatch.setattr(BriefService, "get_for_date", no_brief)
    monkeypatch.setattr(BriefService, "assemble_snapshot", take_snapshot)
    monkeypatch.setattr("app.services.brief_service.groq_json", llm)  # imported by name
    brief = await BriefService(FakeDB([])).generate(on_date=date(2026, 12, 30))
    assert brief.content["quiet"] is quiet  # computed from the snapshot, not the LLM
    assert (brief.headline, brief.content["narrative"]) == ("All quiet", "Nothing moved.")
    assert brief.id  # flushed: the caller reads the id right after its commit


def _rig(monkeypatch, content):
    calls = []

    @asynccontextmanager
    async def session():
        yield SimpleNamespace(commit=_commit)

    async def _commit():
        calls.append("commit")

    async def generate(self):
        return SimpleNamespace(
            id="b1", headline="H", brief_date=date(2026, 12, 30), content=content
        )

    async def push(text, telegram_text):
        calls.append("push")
        return {"pushed": 1}

    monkeypatch.setattr(brief_tasks, "create_task_session", session)
    monkeypatch.setattr(BriefService, "generate", generate)
    monkeypatch.setattr(brief_tasks, "push_text", push)
    return calls


async def test_generate_and_push_withholds_a_quiet_morning(monkeypatch):
    calls = _rig(monkeypatch, {"quiet": True, "narrative": "Nothing moved."})
    out = await brief_tasks._generate_and_push()
    assert out == {"brief_id": "b1", "skipped": "quiet"}
    assert calls == ["commit"]  # the row is kept, nothing is sent


async def test_generate_and_push_sends_a_morning_with_news(monkeypatch):
    calls = _rig(monkeypatch, {"quiet": False, "shipped": ["Login"]})
    out = await brief_tasks._generate_and_push()
    assert out == {"brief_id": "b1", "pushed": 1}
    assert calls == ["commit", "push"]


async def test_a_brief_from_before_the_flag_still_pushes(monkeypatch):
    # generate() returns an existing day's brief unchanged: no flag, no silence.
    calls = _rig(monkeypatch, {"narrative": "written before the gate existed"})
    out = await brief_tasks._generate_and_push()
    assert out["pushed"] == 1
    assert calls == ["commit", "push"]
