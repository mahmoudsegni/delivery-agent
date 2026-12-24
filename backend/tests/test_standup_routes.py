"""The standup router's seven routes had one test between them — ``/start``'s 409 in
``test_standup_empty.py``. The rounds list and detail, the web-form entry, the
transcript paste, the force-close and the link code were exercised by nothing, and
``SubmitEntryRequest.member_id`` was the router's one untyped key (issue #171's
named cut): on master a non-UUID ``member_id`` reached ``db.get(TeamMember,
"junk")`` and was a Postgres 500 — the round lookup in front of it answers 404 /
409 for a bad round, so only a real round exposes it.

No network, no DB, no Redis. The session is a queue-backed fake behind ``get_db``:
``db.get`` answers from its own queue (exhausted → ``None``) and records the key
it was handed — the str the ``UUID(as_uuid=False)`` columns hold — and every
``execute`` pops one row list. ``StandupService`` stays real for the thin routes
and is patched at the class with a non-descriptor recorder where the route is a
one-liner over it (``start_round``, ``ingest_transcript``, ``create_link_code``).
The two Celery tasks are replaced on the task module the way ``test_standup_empty``
does it — the routes import the names inside the function, so the module attribute
is what they get.
"""

from datetime import datetime
from types import SimpleNamespace
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.database import get_db
from app.main import app
from app.models.standup import StandupEntry, StandupRound
from app.models.team import TeamMember
from app.services.groq_client import GroqError
from app.services.standup_service import StandupService
from app.tasks import standup_tasks
from test_grooming_route import override
from test_sprint_lifecycle import _sql

ROUND = "0b9d5f6e-1111-4222-8333-444455556666"
OTHER = "11111111-2222-4333-8444-555555555555"
SARAH = "65812c61-bbff-43bd-aace-5dc8a9470193"
OMAR = "7a1f2c3d-0000-4a0b-9c1d-1234567890ab"
ENTRIES = f"/api/v1/standup/rounds/{ROUND}/entries"


def _nh(key):
    """The way a ``UUID(as_uuid=False)`` column renders a str key under ``literal_binds``."""
    return key.replace("-", "")


class _Sess:
    """``get`` answers from ``gets`` in order (exhausted → None); each ``execute`` pops one row list."""

    def __init__(self, reads=(), gets=()):
        self.stmts, self.lookups, self.adds, self.log = [], [], [], []
        self._reads = iter(reads)
        self._gets = iter(gets)

    async def get(self, model, key):
        self.lookups.append((model.__name__, key))
        return next(self._gets, None)

    async def execute(self, stmt):
        self.stmts.append(stmt)
        rows = next(self._reads, [])
        return SimpleNamespace(
            scalars=lambda: SimpleNamespace(all=lambda: list(rows)),
            scalar_one_or_none=lambda: rows[0] if rows else None,
            all=lambda: list(rows),
        )

    def add(self, obj):
        self.adds.append(obj)

    async def commit(self):
        self.log.append("commit")


class _Rec:
    """A class-level service patch: an instance is not a descriptor, so the route's args arrive verbatim."""

    def __init__(self, answer=None, raise_=None):
        self.answer, self.raise_, self.calls = answer, raise_, []

    async def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if self.raise_ is not None:
            raise self.raise_
        return self.answer


def _round(status="collecting", rid=ROUND):
    # Built without a session: the flush-time defaults are set by hand.
    return StandupRound(
        id=rid,
        status=status,
        trigger="manual",
        expected_count=2,
        created_at=datetime(2026, 12, 23, 8),
    )


def _entry(member=SARAH, done=True):
    return StandupEntry(
        id="e1",
        round_id=ROUND,
        member_id=member,
        yesterday="shipped the form",
        today="review",
        completed=done,
        submitted_at=datetime(2026, 12, 23, 8, 5),
        raw_text={},
    )


def _member(mid=SARAH, name="Sarah Chen"):
    return TeamMember(id=mid, name=name, email=f"{name.split()[0].lower()}@example.com")


def _body(member=SARAH):
    return {"member_id": member, "yesterday": "shipped the form", "today": "review"}


def _call(monkeypatch, method, path, *, reads=(), gets=(), json=None, patches=()):
    session = _Sess(reads, gets)
    queued = []
    guard = SimpleNamespace(
        delay=lambda *a, **k: queued.append(("delay", a)),
        apply_async=lambda *a, **k: queued.append(("apply_async", a, k)),
    )
    monkeypatch.setattr(standup_tasks, "send_standup_question", guard)
    monkeypatch.setattr(standup_tasks, "close_standup_round", guard)
    for name, rec in patches:
        monkeypatch.setattr(StandupService, name, rec)
    app.dependency_overrides[get_db] = override(session)
    try:
        return TestClient(app).request(method, path, json=json), session, queued
    finally:
        app.dependency_overrides.clear()


# ---- POST /start -----------------------------------------------------------------


def test_manual_start_queues_one_question_per_member_and_the_cutoff(monkeypatch):
    members = [_member(), _member(OMAR, "Omar Farouk")]
    rec = _Rec((_round(), members))
    monkeypatch.setattr(StandupService, "start_round", rec)
    res, session, queued = _call(monkeypatch, "POST", "/api/v1/standup/start")
    assert res.status_code == 202, res.text
    assert res.json() == {"round_id": ROUND, "expected_count": 2}
    assert rec.calls == [((), {"trigger": "manual"})]  # "scheduled" is the beat task's word
    assert queued == [
        ("delay", (ROUND, SARAH)),
        ("delay", (ROUND, OMAR)),
        ("apply_async", (), {"args": [ROUND], "countdown": settings.standup_cutoff_seconds}),
    ]
    assert session.stmts == [] and session.log == []  # start_round committed; the route only queues


# ---- GET /rounds -----------------------------------------------------------------


def test_rounds_list_is_newest_first_with_entries_and_no_names(monkeypatch):
    res, session, queued = _call(
        monkeypatch,
        "GET",
        "/api/v1/standup/rounds",
        reads=[[_round(), _round("analyzed", OTHER)], [_entry()], []],
    )
    assert res.status_code == 200, res.text
    assert [r["id"] for r in res.json()] == [ROUND, OTHER]
    sql = _sql(session.stmts[0])
    assert "ORDER BY standup_rounds.created_at DESC" in sql and "LIMIT 20" in sql
    assert f"standup_entries.round_id = '{_nh(ROUND)}'" in _sql(session.stmts[1])
    first, second = res.json()
    assert first["status"] == "collecting" and first["expected_count"] == 2
    assert first["trigger"] == "manual" and first["proposal_id"] is None
    assert first["entries"] == [
        {
            "member_id": SARAH,
            "member_name": None,  # the list never resolves names
            "yesterday": "shipped the form",
            "today": "review",
            "blockers": None,
            "completed": True,
            "submitted_at": "2026-12-23T08:05:00",
        }
    ]
    assert second["status"] == "analyzed" and second["entries"] == []
    assert len(session.stmts) == 3 and queued == []


def test_round_detail_is_404_after_one_lookup(monkeypatch):
    res, session, queued = _call(monkeypatch, "GET", f"/api/v1/standup/rounds/{ROUND}")
    assert res.status_code == 404 and res.json()["detail"] == "Standup round not found"
    assert session.lookups == [("StandupRound", ROUND)]  # the key is the str the column holds
    assert session.stmts == [] and queued == []


def test_round_detail_joins_member_names(monkeypatch):
    res, session, _ = _call(
        monkeypatch,
        "GET",
        f"/api/v1/standup/rounds/{ROUND}",
        gets=[_round()],
        reads=[[_entry(), _entry(OMAR, done=False)], [(SARAH, "Sarah Chen")]],
    )
    assert res.status_code == 200, res.text
    assert [e["member_name"] for e in res.json()["entries"]] == ["Sarah Chen", None]
    assert res.json()["created_at"] == "2026-12-23T08:00:00"
    assert f"standup_entries.round_id = '{_nh(ROUND)}'" in _sql(session.stmts[0])
    sql = _sql(session.stmts[1])  # one statement: the names of every entry's member
    assert "team_members.id, team_members.name" in sql
    assert f"team_members.id IN ('{_nh(SARAH)}', '{_nh(OMAR)}')" in sql
    assert len(session.stmts) == 2


# ---- POST /rounds/{id}/entries ---------------------------------------------------


def test_web_form_entry_records_commits_and_closes_a_complete_round(monkeypatch):
    res, session, queued = _call(
        monkeypatch,
        "POST",
        ENTRIES,
        json=_body(),
        gets=[_round(), _member()],
        reads=[[], [(True,)]],
    )
    assert res.status_code == 200, res.text
    assert res.json() == {"recorded": True, "round_complete": True}
    assert session.lookups == [("StandupRound", ROUND), ("TeamMember", SARAH)]
    assert session.log == ["commit"]
    [added] = session.adds  # nobody outside the prompted list: a fresh entry
    assert (added.round_id, added.member_id, added.completed) == (ROUND, SARAH, True)
    assert added.raw_text["source"] == "web"
    both = _sql(session.stmts[0])
    assert (
        f"standup_entries.round_id = '{_nh(ROUND)}' "
        f"AND standup_entries.member_id = '{_nh(SARAH)}'" in both
    )
    assert "standup_entries.completed" in _sql(session.stmts[1])
    assert f"standup_entries.round_id = '{_nh(ROUND)}'" in _sql(session.stmts[1])
    assert queued == [("delay", (ROUND,))]  # the closer gets the str id


def test_an_incomplete_round_queues_no_close(monkeypatch):
    res, session, queued = _call(
        monkeypatch,
        "POST",
        ENTRIES,
        json=_body(),
        gets=[_round(), _member()],
        reads=[[_entry(done=False)], [(True,), (False,)]],
    )
    assert res.json() == {"recorded": True, "round_complete": False}
    assert session.adds == [] and session.log == ["commit"]  # the existing row is updated in place
    assert queued == []


def test_blockers_are_kept_and_none_stays_none(monkeypatch):
    res, session, _ = _call(
        monkeypatch,
        "POST",
        ENTRIES,
        json={**_body(), "blockers": "waiting on the payment review"},
        gets=[_round(), _member()],
        reads=[[], [(True,)]],
    )
    assert res.status_code == 200
    [added] = session.adds
    assert added.blockers == "waiting on the payment review"
    res, session, _ = _call(
        monkeypatch,
        "POST",
        ENTRIES,
        json=_body(),
        gets=[_round(), _member()],
        reads=[[], [(True,)]],
    )
    [added] = session.adds
    assert added.blockers is None


@pytest.mark.parametrize(
    "missing, detail", [(0, "Standup round not found"), (1, "Team member not found")]
)
def test_an_unknown_round_or_member_is_a_409_before_any_write(monkeypatch, missing, detail):
    gets = [_round(), _member()]
    gets[missing] = None
    res, session, queued = _call(monkeypatch, "POST", ENTRIES, json=_body(), gets=gets)
    assert res.status_code == 409 and res.json()["detail"] == detail
    assert session.log == [] and session.adds == [] and queued == []
    assert len(session.lookups) == missing + 1  # the member is never read for an unknown round


def test_a_closed_round_refuses_the_entry(monkeypatch):
    res, session, queued = _call(
        monkeypatch, "POST", ENTRIES, json=_body(), gets=[_round("analyzed")]
    )
    assert res.status_code == 409 and res.json()["detail"] == "This standup is already closed"
    assert session.lookups == [("StandupRound", ROUND)]
    assert session.stmts == [] and session.log == [] and queued == []


@pytest.mark.parametrize("member", ["junk", "4111", "", SARAH[:-1]])
def test_a_non_uuid_member_id_is_a_422_before_the_lookup(monkeypatch, member):
    """Master: once the round exists, ``db.get(TeamMember, "junk")`` is a Postgres 500."""
    res, session, queued = _call(
        monkeypatch, "POST", ENTRIES, json={**_body(), "member_id": member}, gets=[_round()]
    )
    assert res.status_code == 422, res.text
    assert res.json()["detail"][0]["loc"][-1] == "member_id"
    assert session.lookups == [] and queued == []


def test_an_empty_answer_is_a_422(monkeypatch):
    res, session, _ = _call(monkeypatch, "POST", ENTRIES, json={**_body(), "yesterday": ""})
    assert res.status_code == 422 and res.json()["detail"][0]["loc"][-1] == "yesterday"
    assert session.lookups == []


# ---- POST /rounds/{id}/transcript ------------------------------------------------


def test_transcript_passes_through_and_maps_its_two_errors(monkeypatch):
    rec = _Rec({"prefilled": 2, "unresolved": []})
    res, _, queued = _call(
        monkeypatch,
        "POST",
        f"/api/v1/standup/rounds/{ROUND}/transcript",
        json={"text": "Sarah: shipped the form"},
        patches=[("ingest_transcript", rec)],
    )
    assert res.status_code == 200 and res.json() == {"prefilled": 2, "unresolved": []}
    assert rec.calls == [((ROUND, "Sarah: shipped the form"), {})]  # the round id as a str
    rec = _Rec(raise_=ValueError("No open standup round"))
    res, _, _ = _call(
        monkeypatch,
        "POST",
        f"/api/v1/standup/rounds/{ROUND}/transcript",
        json={"text": "x"},
        patches=[("ingest_transcript", rec)],
    )
    assert res.status_code == 409 and res.json()["detail"] == "No open standup round"
    rec = _Rec(raise_=GroqError("Groq is down"))
    res, _, _ = _call(
        monkeypatch,
        "POST",
        f"/api/v1/standup/rounds/{ROUND}/transcript",
        json={"text": "x"},
        patches=[("ingest_transcript", rec)],
    )
    assert res.status_code == 503 and res.json()["detail"] == "Groq is down"
    assert queued == []


def test_an_empty_transcript_is_a_422(monkeypatch):
    res, _, _ = _call(
        monkeypatch,
        "POST",
        f"/api/v1/standup/rounds/{ROUND}/transcript",
        json={"text": ""},
        patches=[("ingest_transcript", _Rec({}))],
    )
    assert res.status_code == 422 and res.json()["detail"][0]["loc"][-1] == "text"


# ---- POST /rounds/{id}/close -----------------------------------------------------


def test_force_close_queues_the_closer_and_touches_no_session(monkeypatch):
    res, session, queued = _call(monkeypatch, "POST", f"/api/v1/standup/rounds/{ROUND}/close")
    assert res.status_code == 202 and res.json() == {"status": "closing", "round_id": ROUND}
    assert queued == [("delay", (ROUND,))]
    assert session.stmts == [] and session.lookups == [] and session.log == []


# ---- POST /link-code/{member_id} -------------------------------------------------


def test_link_code_carries_the_telegram_deep_link(monkeypatch):
    monkeypatch.setattr(settings, "telegram_bot_username", "dar_bot")
    rec = _Rec("AB12CD")
    res, session, _ = _call(
        monkeypatch,
        "POST",
        f"/api/v1/standup/link-code/{SARAH}",
        patches=[("create_link_code", rec)],
    )
    assert res.status_code == 200, res.text
    assert res.json() == {"code": "AB12CD", "deep_link": "https://t.me/dar_bot?start=AB12CD"}
    [call] = rec.calls
    assert call[0] == (UUID(SARAH),)  # the service str()s it for Redis
    assert session.stmts == [] and session.lookups == []


def test_link_code_without_a_bot_username_has_no_deep_link(monkeypatch):
    monkeypatch.setattr(settings, "telegram_bot_username", "")
    res, _, _ = _call(
        monkeypatch,
        "POST",
        f"/api/v1/standup/link-code/{SARAH}",
        patches=[("create_link_code", _Rec("AB12CD"))],
    )
    assert res.json() == {"code": "AB12CD", "deep_link": None}


# ---- the typed keys --------------------------------------------------------------


@pytest.mark.parametrize(
    "method, path",
    [
        ("GET", "/api/v1/standup/rounds/not-a-uuid"),
        ("POST", "/api/v1/standup/rounds/not-a-uuid/entries"),
        ("POST", "/api/v1/standup/rounds/not-a-uuid/transcript"),
        ("POST", "/api/v1/standup/rounds/not-a-uuid/close"),
        ("POST", "/api/v1/standup/link-code/4111"),
    ],
)
def test_a_non_uuid_path_key_is_a_422_before_the_handler(monkeypatch, method, path):
    """These four were typed from the day they were written — pinned so they stay that way."""
    res, session, queued = _call(monkeypatch, method, path, json=_body())
    assert res.status_code == 422, res.text
    assert session.lookups == [] and session.stmts == [] and queued == []
