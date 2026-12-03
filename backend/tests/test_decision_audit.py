"""Pure tests for the decision audit CSV (issue #80).

No network, no DB: the route is called directly with a fake session that
replays one canned result and records the query, so the filter (decided
states only, newest first) and the exact CSV bytes are what is asserted.
"""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

from app.api.v1.exec import export_decisions_csv
from app.models.proposal import Proposal

UTC = timezone.utc


def prop(state, reviewed_at, created_at, **kw):
    return Proposal(
        id=kw.pop("id", state),
        type=kw.pop("type", "priority_change"),
        state=state,
        reviewed_at=reviewed_at,
        created_at=created_at,
        **kw,
    )


# Newest first, as the ORDER BY would deliver. Row 3 is what SQLite hands
# back: naive timestamps that mean UTC.
DECIDED = [
    prop(
        "rejected",
        datetime(2026, 11, 22, 14, 0, tzinfo=UTC),
        datetime(2026, 11, 21, 14, 0, tzinfo=UTC),
        type="task_assignment",
        scope="project",
        created_by_agent=None,
        reviewed_by="X-User-Name",
        reasoning="Promote TASK-4121 to the top of the backlog",
    ),
    prop(
        "approved",
        datetime(2026, 11, 20, 10, 30, tzinfo=UTC),
        datetime(2026, 11, 20, 8, 0, tzinfo=UTC),
        scope="stream",
        created_by_agent="sprint-planner",
        reviewed_by="mahmoud",
        reasoning="Raise TASK-4120 to high: blocks the Storefront release\nsecond line is dropped",
    ),
    prop(
        "executed",
        datetime(2026, 11, 1, 5, 0),
        datetime(2026, 11, 1, 0, 0),
        type="risk_note",
        scope="portfolio",
        created_by_agent="portfolio-agent",
        reviewed_by=None,
        reasoning=None,
    ),
]

EXPECTED_CSV = (
    "decided_at,decision,type,scope,authored_by,decided_by,wait_hours,summary\r\n"
    "2026-11-22T14:00:00+00:00,rejected,task_assignment,project,human,X-User-Name,24.0,"
    "Promote TASK-4121 to the top of the backlog\r\n"
    "2026-11-20T10:30:00+00:00,approved,priority_change,stream,agent:sprint-planner,mahmoud,2.5,"
    "Raise TASK-4120 to high: blocks the Storefront release\r\n"
    "2026-11-01T05:00:00+00:00,executed,risk_note,portfolio,agent:portfolio-agent,,5.0,Risk note\r\n"
)


class FakeDB:
    def __init__(self, rows):
        self.rows: list = rows
        self.query: Any = None

    async def execute(self, query):
        self.query = query
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: self.rows))


def test_decisions_csv_rows_header_and_wait_hours():
    r = asyncio.run(export_decisions_csv(FakeDB(DECIDED)))
    assert r.status_code == 200
    assert r.media_type == "text/csv"
    assert r.headers["content-disposition"] == 'attachment; filename="decisions.csv"'
    assert bytes(r.body).decode() == EXPECTED_CSV


def test_query_filters_to_decided_states_newest_first():
    db = FakeDB([])
    asyncio.run(export_decisions_csv(db))
    sql = str(db.query)
    assert "ORDER BY proposals.reviewed_at DESC" in sql
    # in_() compiles to one expanding bind holding the whole tuple.
    assert list(db.query.compile().params.values()) == [["approved", "rejected", "executed", "failed"]]


def test_no_decisions_is_header_only():
    r = asyncio.run(export_decisions_csv(FakeDB([])))
    assert bytes(r.body).decode() == EXPECTED_CSV.split("\r\n")[0] + "\r\n"
