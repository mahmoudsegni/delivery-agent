"""``GET /api/v1/portfolio`` listed every proposal above a single PM's altitude
forever — a rejected or executed escalation included — under a page whose empty
state says "No open escalations" and whose Approve / Decline buttons answer 400
on any state but ``pending_review`` (issue #181). The route was also the one
router no test named.

No network, no DB. ``StreamService`` / ``ConfidenceService`` are patched at the
class with ``test_dashboard_routes._Rec`` (an instance is not a descriptor, so
the route's args arrive verbatim), the session is ``test_standup_routes._Sess``
(one row list per ``execute``) and the one statement is pinned by its
literal-bound SQL: the state filter is a second ``where``, ANDed — as a third
``or_`` branch it would list every pending proposal in the system.
"""

from datetime import datetime
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.database import get_db
from app.main import app
from app.models.proposal import Proposal
from app.services.confidence_service import ConfidenceService
from app.services.stream_service import StreamService
from test_dashboard_routes import _Rec
from test_grooming_route import override
from test_sprint_lifecycle import _sql
from test_standup_routes import _Sess

STOREFRONT = "0b023a10-0000-4000-8000-000000000001"
PLATFORM = "0b023a10-0000-4000-8000-000000000002"
SARAH = "65812c61-bbff-43bd-aace-5dc8a9470193"
# A None key on purpose: the ownerless stream must read the route's own guard, not the map.
OWNERS = {SARAH: "Sarah Chen", None: "Omar Farouk"}
ROLLUPS = {
    STOREFRONT: {"status": "On track", "direction": "improving", "sprint_count": 2},
    PLATFORM: {"status": "At risk", "direction": "declining", "sprint_count": 1},
}
TREND = [{"date": "2030-12-25", "value": 72.5}]
STREAMS = [
    SimpleNamespace(id=STOREFRONT, name="Storefront", owner_id=SARAH),
    SimpleNamespace(id=PLATFORM, name="Platform", owner_id=None),
]


def _proposal(pid, **over):
    # Built without a session: every column the route reads is set by hand.
    row = Proposal(
        id=pid,
        type="release_slip",
        scope="portfolio",
        escalated=False,
        stream_id=None,
        state="pending_review",
        reasoning="Storefront checkout slipped twice",
        confidence="high",
        created_at=datetime(2030, 12, 25, 8),
    )
    for key, value in over.items():
        setattr(row, key, value)
    return row


class _Rollup(_Rec):
    """``get_stream_rollup`` answers per stream id and records the ids, in order."""

    async def __call__(self, *args):
        self.calls.append(*args)
        return self.answer[args[0]]


def _call(monkeypatch, reads=()):
    session = _Sess(reads)
    rollup = _Rollup(ROLLUPS)
    for cls, name, rec in [
        (StreamService, "list_streams", _Rec(STREAMS)),
        (StreamService, "owner_names", _Rec(OWNERS)),
        (ConfidenceService, "get_stream_rollup", rollup),
        (ConfidenceService, "get_portfolio_trend", _Rec(TREND)),
        (ConfidenceService, "get_portfolio_confidence", _Rec(71.0)),
    ]:
        monkeypatch.setattr(cls, name, rec)
    app.dependency_overrides[get_db] = override(session)
    try:
        res = TestClient(app).get("/api/v1/portfolio")
        assert res.status_code == 200, res.text
        return res.json(), session, rollup
    finally:
        app.dependency_overrides.clear()


def test_escalations_are_the_open_proposals_above_a_pm(monkeypatch):
    rows = [
        _proposal("0b023a10-0000-4000-8000-0000000000a1"),
        _proposal("0b023a10-0000-4000-8000-0000000000a2"),
    ]
    body, session, _ = _call(monkeypatch, reads=[rows])
    assert [e["id"] for e in body["escalations"]] == [r.id for r in rows]  # the session's order
    assert len(session.stmts) == 1  # the route's one statement
    assert _sql(session.stmts[0]).endswith(
        "WHERE (proposals.scope IN ('stream', 'portfolio') OR proposals.escalated IS true) "
        "AND proposals.state = 'pending_review' ORDER BY proposals.created_at DESC"
    )


def test_no_open_escalations_is_an_empty_list(monkeypatch):
    body, _, _ = _call(monkeypatch)  # the query answers nothing
    assert body["escalations"] == []  # the page's "No open escalations"


def test_stream_rows_carry_the_owner_and_the_rollup(monkeypatch):
    body, _, rollup = _call(monkeypatch)
    assert body["streams"] == [
        {
            "id": STOREFRONT,
            "name": "Storefront",
            "owner_name": "Sarah Chen",
            "status": "On track",
            "direction": "improving",
            "sprint_count": 2,
        },
        {
            "id": PLATFORM,
            "name": "Platform",
            "owner_name": None,  # never owners.get(None)
            "status": "At risk",
            "direction": "declining",
            "sprint_count": 1,
        },
    ]
    assert rollup.calls == [STOREFRONT, PLATFORM]  # once per stream, in list order


def test_escalation_rows_map_every_field(monkeypatch):
    row = _proposal(
        "0b023a10-0000-4000-8000-0000000000a1",
        type="blocker_resolution",
        scope="project",
        escalated=True,
        stream_id=STOREFRONT,
        reasoning="Checkout needs a second reviewer",
        confidence="medium",
        created_at=datetime(2030, 12, 24, 15, 30),
    )
    body, _, _ = _call(monkeypatch, reads=[[row]])
    assert body["escalations"] == [
        {
            "id": row.id,
            "type": "blocker_resolution",
            "scope": "project",
            "escalated": True,
            "stream_id": STOREFRONT,
            "state": "pending_review",
            "reasoning": "Checkout needs a second reviewer",
            "confidence": "medium",
            "created_at": "2030-12-24T15:30:00",
        }
    ]


def test_confidence_trend_and_average_pass_through(monkeypatch):
    body, _, _ = _call(monkeypatch)
    assert body["confidence_trend"] == [{"date": "2030-12-25", "value": 72.5}]
    assert body["avg_confidence"] == 71.0
