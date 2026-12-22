"""The morning-brief and stream routes — four in ``app/api/v1/briefs.py``, two in
``app/api/v1/streams.py`` — had one test between them (``test_brief_markdown.py``
covers the markdown export's 200 / 404); the list, latest, generate-now and both
stream routes were exercised by nothing (issue #170, #168's named cut).

No network, no DB. Both routers take the session through ``get_db`` (overridden
with the queue-backed ``_Sess``); ``BriefService`` / ``StreamService`` /
``ConfidenceService`` are patched at the class where the route's own statement is
what matters, and left real where the route is a one-liner over them
(``latest``). ``push_brief_to_chat`` is looked up as a module global of the brief
router, so the recorder replaces it THERE.
"""

from datetime import date, datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.api.v1 import briefs as briefs_api
from app.config import settings
from app.database import get_db
from app.main import app
from app.models.brief import Brief
from app.models.proposal import Proposal
from app.models.stream import Stream
from app.services.brief_service import BriefService
from app.services.confidence_service import ConfidenceService
from app.services.groq_client import GroqError
from app.services.stream_service import StreamService
from test_grooming_route import override
from test_sprint_lifecycle import _sql

STREAM_ID = "65812c61-bbff-43bd-aace-5dc8a9470193"
BRIEF_ID = "0b9d5f6e-1111-4222-8333-444455556666"
NO_KEY = "Groq API key not configured. Set GROQ_API_KEY environment variable."


class _Sess:
    """One row list per execute (exhausted → none), commits counted; ``log``
    interleaves them with the queued pushes."""

    def __init__(self, reads=()):
        self.stmts, self.log = [], []
        self.commits = 0
        self._reads = iter(reads)

    async def execute(self, stmt):
        self.stmts.append(stmt)
        rows = next(self._reads, [])
        return SimpleNamespace(
            scalars=lambda: SimpleNamespace(all=lambda: rows),
            scalar_one_or_none=lambda: rows[0] if rows else None,
        )

    async def commit(self):
        self.commits += 1
        self.log.append("commit")


def _brief(n=1, day=date(2026, 12, 21)):
    # Built without a session: BriefResponse validates the flush-time defaults, so they are set by hand.
    return Brief(
        id=f"{BRIEF_ID[:-1]}{n}",
        brief_date=day,
        headline=f"Day {n}",
        content={"narrative": f"n{n}"},
        created_at=datetime(2026, 12, 21, 8),
        updated_at=None,
    )


def _call(monkeypatch, method, path, reads=()):
    session = _Sess(reads)
    monkeypatch.setattr(
        briefs_api,
        "push_brief_to_chat",
        SimpleNamespace(delay=lambda bid: session.log.append(f"push:{bid}")),
    )
    app.dependency_overrides[get_db] = override(session)
    try:
        return TestClient(app).request(method, path), session
    finally:
        app.dependency_overrides.clear()


def _post_generate(monkeypatch):
    return _call(monkeypatch, "POST", "/api/v1/briefs/generate")


# ---- briefs: list / latest ----------------------------------------------------


def test_briefs_list_is_newest_first_within_the_limit(monkeypatch):
    older, newer = _brief(1, date(2026, 12, 20)), _brief(2)
    res, session = _call(monkeypatch, "GET", "/api/v1/briefs?limit=7", [[newer, older]])
    assert res.status_code == 200 and [b["id"] for b in res.json()] == [newer.id, older.id]
    assert res.json()[0] == {
        "id": newer.id,
        "brief_date": "2026-12-21",
        "headline": "Day 2",
        "content": {"narrative": "n2"},
        "created_at": "2026-12-21T08:00:00",
        "updated_at": None,
    }
    sql = _sql(session.stmts[0])
    assert "ORDER BY briefs.brief_date DESC" in sql and "LIMIT 7" in sql


def test_briefs_list_defaults_to_thirty(monkeypatch):
    res, session = _call(monkeypatch, "GET", "/api/v1/briefs")
    assert res.status_code == 200 and res.json() == []
    assert "LIMIT 30" in _sql(session.stmts[0])


@pytest.mark.parametrize("limit", ["0", "-1", "366"])
def test_an_out_of_range_limit_is_a_422_before_the_session(monkeypatch, limit):
    """Master: ``?limit=-1`` is a 500 on Postgres ("LIMIT must not be negative")."""
    res, session = _call(monkeypatch, "GET", f"/api/v1/briefs?limit={limit}")
    assert res.status_code == 422 and res.json()["detail"][0]["loc"][-1] == "limit"
    assert session.stmts == []


def test_latest_is_the_newest_brief_or_json_null(monkeypatch):
    res, session = _call(monkeypatch, "GET", "/api/v1/briefs/latest")
    assert res.status_code == 200 and res.json() is None  # the notification poller's "nothing yet"
    sql = _sql(session.stmts[0])
    assert "ORDER BY briefs.brief_date DESC" in sql and "LIMIT 1" in sql
    res, _ = _call(monkeypatch, "GET", "/api/v1/briefs/latest", [[_brief()]])
    assert res.json()["id"] == _brief().id and res.json()["headline"] == "Day 1"


def test_markdown_refuses_a_non_uuid_id_before_the_session(monkeypatch):
    """Master: a 500 on Postgres — the key goes straight to a UUID(as_uuid=False) column."""
    res, session = _call(monkeypatch, "GET", "/api/v1/briefs/not-a-uuid/markdown")
    assert res.status_code == 422 and res.json()["detail"][0]["loc"][-1] == "brief_id"
    assert session.stmts == []


# ---- briefs: generate now -----------------------------------------------------


def test_generate_without_a_groq_key_is_a_503_and_touches_nothing(monkeypatch):
    monkeypatch.setattr(settings, "groq_api_key", "")
    res, session = _post_generate(monkeypatch)
    assert res.status_code == 503 and res.json()["detail"] == NO_KEY
    assert (session.stmts, session.commits, session.log) == ([], 0, [])


@pytest.mark.parametrize("error", [GroqError("down"), ValueError("bad json")])
def test_generate_maps_a_model_failure_to_a_502_and_pushes_nothing(monkeypatch, error):
    monkeypatch.setattr(settings, "groq_api_key", "gk_x")

    async def _boom(self, force=False):
        raise error

    monkeypatch.setattr(BriefService, "generate", _boom)
    res, session = _post_generate(monkeypatch)
    assert res.status_code == 502 and res.json()["detail"] == f"Brief generation failed: {error}"
    assert (session.commits, session.log) == (0, [])


def test_generate_commits_before_queuing_the_push_and_answers_the_brief(monkeypatch):
    monkeypatch.setattr(settings, "groq_api_key", "gk_x")
    brief, calls = _brief(), []

    async def _generate(self, force=False):
        calls.append(force)
        return brief

    monkeypatch.setattr(BriefService, "generate", _generate)
    res, session = _post_generate(monkeypatch)
    assert (
        res.status_code == 200
        and res.json()["id"] == brief.id
        and res.json()["headline"] == "Day 1"
    )
    assert calls == [True]  # the button regenerates today's brief in place
    assert (session.commits, session.log) == (1, ["commit", f"push:{brief.id}"])


# ---- streams: list / detail ---------------------------------------------------

_MISSING = object()


def _stream(owner_id=None):
    return Stream(id=STREAM_ID, name="Storefront", description="D2C storefront", owner_id=owner_id)


def _patch_streams(monkeypatch, *, stream=_MISSING, owners=None, sprints=()):
    """Every service read the detail route makes; ``stream=None`` is the 404 path."""
    stream = _stream() if stream is _MISSING else stream
    owners = {} if owners is None else owners
    conf = {
        "sprint_id": "s1",
        "sprint_name": "Sprint 1",
        "status": "active",
        "confidence_value": 71.5,
    }

    async def _get_stream(self, stream_id):
        return stream

    async def _owner_names(self):
        return owners

    async def _get_stream_sprints(self, stream_id):
        return list(sprints)

    async def _rollup(self, stream_id):
        return {"status": "At risk", "direction": "improving"}

    async def _conf(self, sprint):
        return conf

    monkeypatch.setattr(StreamService, "get_stream", _get_stream)
    monkeypatch.setattr(StreamService, "owner_names", _owner_names)
    monkeypatch.setattr(StreamService, "get_stream_sprints", _get_stream_sprints)
    monkeypatch.setattr(ConfidenceService, "get_stream_rollup", _rollup)
    monkeypatch.setattr(ConfidenceService, "get_sprint_confidence", _conf)


def test_streams_list_is_id_and_name(monkeypatch):
    async def _list(self):
        return [_stream(), Stream(id="x", name="Loyalty")]

    monkeypatch.setattr(StreamService, "list_streams", _list)
    res, _ = _call(monkeypatch, "GET", "/api/v1/streams")
    assert res.status_code == 200
    assert res.json() == [{"id": STREAM_ID, "name": "Storefront"}, {"id": "x", "name": "Loyalty"}]


def test_an_unknown_stream_is_a_404_naming_the_id(monkeypatch):
    _patch_streams(monkeypatch, stream=None)
    res, session = _call(monkeypatch, "GET", f"/api/v1/streams/{STREAM_ID}")
    assert res.status_code == 404 and res.json()["detail"] == f"Stream not found: {STREAM_ID}"
    assert session.stmts == []  # the queue read never runs


def test_stream_detail_carries_the_rollup_the_owner_and_only_this_stream_s_project_proposals(
    monkeypatch,
):
    proposal = Proposal(
        id="p1",
        type="blocker_detection",
        state="pending_review",
        scope="project",
        content={"k": 1},
        reasoning="why",
        confidence="high",
        created_at=datetime(2026, 12, 21, 9),
    )
    _patch_streams(
        monkeypatch,
        stream=_stream(owner_id="m1"),
        owners={"m1": "Dana"},
        sprints=[SimpleNamespace(id="s1")],
    )
    res, session = _call(monkeypatch, "GET", f"/api/v1/streams/{STREAM_ID}", [[proposal]])
    body = res.json()
    assert res.status_code == 200
    assert (body["id"], body["name"], body["description"], body["owner_name"]) == (
        STREAM_ID,
        "Storefront",
        "D2C storefront",
        "Dana",
    )
    assert (body["status"], body["direction"]) == ("At risk", "improving")
    assert body["sprints"] == [
        {
            "sprint_id": "s1",
            "sprint_name": "Sprint 1",
            "status": "active",
            "confidence_value": 71.5,
            "factors": None,
            "trend": [],
        }
    ]
    assert body["proposals"] == [
        {
            "id": "p1",
            "type": "blocker_detection",
            "state": "pending_review",
            "scope": "project",
            "content": {"k": 1},
            "reasoning": "why",
            "confidence": "high",
            "created_at": "2026-12-21T09:00:00",
        }
    ]
    sql = _sql(
        session.stmts[0]
    )  # the route's ONE statement: this stream's project-scope queue, newest first
    # proposals.stream_id is a UUID(as_uuid=False) column: under literal_binds the literal renders without hyphens
    assert (
        "WHERE proposals.stream_id = '65812c61bbff43bdaace5dc8a9470193' AND proposals.scope = 'project'"
        in sql
    )
    assert "ORDER BY proposals.created_at DESC" in sql


def test_a_stream_without_an_owner_has_no_owner_name(monkeypatch):
    _patch_streams(monkeypatch)
    res, _ = _call(monkeypatch, "GET", f"/api/v1/streams/{STREAM_ID}")
    assert res.status_code == 200 and res.json()["owner_name"] is None


def test_a_non_uuid_stream_id_is_a_422_before_the_session(monkeypatch):
    """Master: a 500 on Postgres — the key goes straight to a UUID(as_uuid=False) column."""
    res, session = _call(monkeypatch, "GET", "/api/v1/streams/not-a-uuid")
    assert res.status_code == 422 and res.json()["detail"][0]["loc"][-1] == "stream_id"
    assert session.stmts == []
