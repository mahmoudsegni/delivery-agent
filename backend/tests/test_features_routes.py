"""The features router's two routes had no test (issue #177). ``POST /api/v1/features``
had two holes: a ``stream_id`` naming no stream failed the FK at commit as a 500 (the
Board's inline "Create feature" shows only the fallback text), and a whitespace-only
name was stored verbatim (``min_length=1`` passes on ``"   "``).

No network, no DB. The session is ``test_standup_routes._Sess`` plus what the create
route needs: ``add`` numbers the row the way a flush would (a ``Feature`` built without a
session has ``id=None``, which ``FeatureResponse`` rejects) and ``refresh`` stamps
``created_at``. ``_sql`` is ``test_sprint_lifecycle._sql``, ``override`` is
``test_grooming_route.override``.
"""

from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from app.database import get_db
from app.main import app
from app.models.feature import Feature
from app.models.stream import Stream
from test_grooming_route import override
from test_sprint_lifecycle import _sql
from test_standup_routes import _Sess as _Base
from test_standup_routes import _nh

STREAM = "0b9d5f6e-1111-4222-8333-444455556666"
NOW = datetime(2026, 12, 24, 9)
URL = "/api/v1/features"
_ID = "{:08d}-0000-4000-8000-000000000000"  # a valid UUID per row number


class _Sess(_Base):
    def add(self, obj):
        obj.id = _ID.format(len(self.adds) + 1)
        self.adds.append(obj)

    async def refresh(self, obj):
        self.log.append("refresh")
        obj.created_at = NOW


def _call(method, path, *, reads=(), gets=(), json=None):
    session = _Sess(reads, gets)
    app.dependency_overrides[get_db] = override(session)
    try:
        return TestClient(app).request(method, path, json=json), session
    finally:
        app.dependency_overrides.clear()


def _feature(name, n):
    return Feature(id=_ID.format(n), name=name, description=None, stream_id=STREAM, created_at=NOW)


def _loc(res):
    return res.json()["detail"][0]["loc"][-1]


# ---- GET /features ---------------------------------------------------------------


def test_list_is_ordered_by_name_with_a_total_and_no_filter():
    res, session = _call("GET", URL, reads=[[_feature("Beta", 2), _feature("Alpha", 1)]])
    assert res.status_code == 200, res.text
    body = res.json()
    assert [f["name"] for f in body["features"]] == ["Beta", "Alpha"]  # the session's order
    assert body["total"] == 2
    sql = _sql(session.stmts[0])
    assert "ORDER BY features.name" in sql and "WHERE" not in sql


def test_list_scoped_to_a_stream_binds_the_str_key():
    res, session = _call("GET", f"{URL}?stream_id={STREAM}", reads=[[]])
    assert res.status_code == 200, res.text
    assert f"WHERE features.stream_id = '{_nh(STREAM)}'" in _sql(session.stmts[0])


def test_list_empty_is_zero_not_null():
    res, _ = _call("GET", URL, reads=[[]])
    assert res.status_code == 200 and res.json() == {"features": [], "total": 0}


def test_list_bad_stream_id_is_422_before_the_session():
    res, session = _call("GET", f"{URL}?stream_id=junk")
    assert res.status_code == 422 and _loc(res) == "stream_id"
    assert session.stmts == []


# ---- POST /features --------------------------------------------------------------


def test_create_strips_the_name_links_the_stream_and_commits():
    res, session = _call(
        "POST",
        URL,
        json={"name": "  Group Messaging  ", "description": " d ", "stream_id": STREAM},
        gets=[Stream(id=STREAM, name="Storefront")],
    )
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["name"] == "Group Messaging" and body["description"] == "d"
    assert body["stream_id"] == STREAM
    assert session.lookups == [("Stream", STREAM)]
    [row] = session.adds
    assert row.stream_id == STREAM and isinstance(row.stream_id, str)
    assert session.log == ["commit", "refresh"]


def test_create_without_a_stream_skips_the_lookup():
    res, session = _call("POST", URL, json={"name": "Payments"})
    assert res.status_code == 201, res.text
    assert res.json()["stream_id"] is None
    assert session.lookups == []


def test_create_unknown_stream_is_404_and_writes_nothing():
    res, session = _call("POST", URL, json={"name": "Probe bogus", "stream_id": STREAM})
    assert res.status_code == 404, res.text
    assert res.json()["detail"] == f"Stream not found: {STREAM}"
    assert session.adds == [] and session.log == []


def test_create_whitespace_name_is_422_before_the_lookup():
    res, session = _call("POST", URL, json={"name": "   ", "stream_id": STREAM})
    assert res.status_code == 422, res.text
    assert _loc(res) == "name" and res.json()["detail"][0]["type"] == "string_too_short"
    assert session.lookups == []  # the body is refused before the stream lookup runs


@pytest.mark.parametrize("name", ["", "x" * 201])
def test_create_empty_or_long_name_is_422(name):
    res, _ = _call("POST", URL, json={"name": name})
    assert res.status_code == 422 and _loc(res) == "name"


def test_create_bad_stream_id_is_422_before_the_lookup():
    res, session = _call("POST", URL, json={"name": "Payments", "stream_id": "junk"})
    assert res.status_code == 422 and _loc(res) == "stream_id"
    assert session.lookups == []
