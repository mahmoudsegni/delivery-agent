"""The dashboard routes' eight sprint / stream keys — two path, six query — were
typed ``str`` and handed straight to a ``UUID(as_uuid=False)`` column, so on
Postgres a typo was a 500 (issue #171, the last of #168's class, #170's named
cut). ``/sprint/active`` is its own route declared first, so the literal never
reaches ``/sprint/{sprint_id}`` and both path keys are plain ``UUID``.

No network, no DB. Every route here is a one-liner over ``DashboardService``
(the snapshot over ``ConfidenceService``), so both are patched at the class
with a recorder: the pins are the 422 BEFORE the handler and the exact args
each service is handed — the str the column holds, never a ``UUID`` object.
"""

from datetime import date

import pytest
from fastapi.testclient import TestClient

from app.database import get_db
from app.main import app
from app.schemas.dashboard import (
    DeliverySummary,
    FlowMetrics,
    InvestmentProfileResponse,
    RoadmapResponse,
    VelocityResponse,
)
from app.services.confidence_service import ConfidenceService
from app.services.dashboard_service import DashboardService
from test_brief_stream_routes import _Sess
from test_grooming_route import override

P = "/api/v1/dashboard"
SPRINT = "68446c76-5dec-4341-a70e-e487ef161814"
BAD = "not-a-uuid"

# (method, path template, key name, service method, its answer, the args it is handed)
ROUTES = [
    ("GET", f"{P}/sprint/{{k}}", "sprint_id", "sprint_dashboard", None, (SPRINT,)),
    ("POST", f"{P}/sprint/{{k}}/snapshot", "sprint_id", "snapshot_sprint", object(), (SPRINT,)),
    ("GET", f"{P}/team-load?sprint_id={{k}}", "sprint_id", "team_load", [], (SPRINT,)),
    (
        "GET",
        f"{P}/investment?sprint_id={{k}}",
        "sprint_id",
        "investment_profile",
        InvestmentProfileResponse(rows=[], sprint_id=SPRINT, sprint_name=None, total_points=0),
        (SPRINT,),
    ),
    (
        "GET",
        f"{P}/velocity?stream_id={{k}}",
        "stream_id",
        "velocity_history",
        VelocityResponse(points=[]),
        (SPRINT, 8),
    ),
    (
        "GET",
        f"{P}/delivery-summary?stream_id={{k}}",
        "stream_id",
        "delivery_summary",
        DeliverySummary(days=14, completed=0, points=0, daily=[]),
        (14, SPRINT),
    ),
    (
        "GET",
        f"{P}/flow?stream_id={{k}}",
        "stream_id",
        "flow_metrics",
        FlowMetrics(days=30, throughput=[], items=[], cfd=[], aging_wip=[]),
        (30, SPRINT),
    ),
    (
        "GET",
        f"{P}/roadmap?stream_id={{k}}",
        "stream_id",
        "roadmap",
        RoadmapResponse(items=[], today=date(2031, 1, 2)),
        (SPRINT,),
    ),
]
IDS = [r[3] for r in ROUTES]


class _Rec:
    """A service method standing in for the real one: records its args, answers.
    An instance is not a descriptor, so no ``self`` is bound — the route's args
    arrive verbatim."""

    def __init__(self, answer):
        self.answer, self.calls = answer, []

    async def __call__(self, *args):
        self.calls.append(args)
        return self.answer


@pytest.fixture
def recs(monkeypatch):
    by_method = {name: _Rec(answer) for _, _, _, name, answer, _ in ROUTES}
    for name, rec in by_method.items():
        monkeypatch.setattr(
            ConfidenceService if name == "snapshot_sprint" else DashboardService, name, rec
        )
    return by_method


def _call(method, path):
    session = _Sess()
    app.dependency_overrides[get_db] = override(session)
    try:
        return TestClient(app).request(method, path), session
    finally:
        app.dependency_overrides.clear()


@pytest.mark.parametrize("method, template, key, service, _, __", ROUTES, ids=IDS)
def test_a_non_uuid_key_is_a_422_before_the_handler(recs, method, template, key, service, _, __):
    """Master: all eight are 500s on Postgres ("invalid input syntax for type uuid")."""
    res, session = _call(method, template.format(k=BAD))
    assert res.status_code == 422
    assert res.json()["detail"][0]["loc"][-1] == key
    assert session.stmts == [] and recs[service].calls == []


@pytest.mark.parametrize("method, template, key, service, _, args", ROUTES, ids=IDS)
def test_a_well_formed_key_reaches_the_service_as_the_str_the_column_holds(
    recs, method, template, key, service, _, args
):
    res, _ = _call(method, template.format(k=SPRINT))
    assert recs[service].calls == [args]  # the str, never a UUID object
    if service == "sprint_dashboard":  # the fake answers None → the route's 404 names the key
        assert res.status_code == 404
        assert res.json()["detail"] == f"Sprint not found: {SPRINT}"
    elif service == "snapshot_sprint":
        assert res.status_code == 200 and res.json() == {"snapshotted": True}
    else:
        assert res.status_code == 200


def test_the_active_literal_is_the_active_route_not_a_key(recs):
    """/sprint/active is declared first: it resolves the active sprint, never a lookup by "active"."""
    res, _ = _call("GET", f"{P}/sprint/active")
    assert res.status_code == 200 and res.json() is None  # the fake answers "no active sprint"
    assert recs["sprint_dashboard"].calls == [(None,)]


@pytest.mark.parametrize(
    "path, service, args",
    [
        (f"{P}/velocity", "velocity_history", (None, 8)),
        (f"{P}/team-load", "team_load", (None,)),
        (f"{P}/roadmap", "roadmap", (None,)),
        (f"{P}/flow", "flow_metrics", (30, None)),
    ],
)
def test_a_left_out_query_key_passes_none(recs, path, service, args):
    res, _ = _call("GET", path)
    assert res.status_code == 200 and recs[service].calls == [args]
