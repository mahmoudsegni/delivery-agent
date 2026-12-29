"""The team router had ten routes and no test naming any of them (issue #198):
``GET /api/v1/team/members`` (the Workforce page's roster and the absence modal's
member picker), the five member CRUD routes and the three absence routes —
``/calendar.ics`` is ``test_ics.py``'s and the ``/off`` command's suites drive
``record_time_off``. Reading them for the test found the router's one unbounded
``skip`` / ``limit`` pair: ``?limit=-1`` reached Postgres as ``LIMIT -1`` and was a
500, ``?skip=-1`` the same on ``OFFSET``, ``?limit=0`` a 200 empty page — the class
#180 closed for the Board's list and #192 for the proposals list.

No network, no DB. The session is ``test_standup_routes._Sess`` plus what these
routes need: ``execute`` also answers ``scalar()`` (the list's count), ``add`` /
``add_all`` number a ``TeamMember`` / ``MemberAbsence`` the way a flush would
(``id``, ``created_at``), ``flush`` logs and raises ``IntegrityError`` when the
session's ``dup`` flag is set (the unique email), ``rollback`` logs, ``delete``
records. The routes never commit themselves — the commit is ``get_db``'s, which the
override replaces — so a case's ``log`` is the route's own writes. ``TeamService``
stays real throughout. ``_sql`` is ``test_sprint_lifecycle``'s, ``override`` is
``test_grooming_route``'s, ``SARAH`` / ``OMAR`` are ``test_standup_routes``'. The
lookups bind a ``UUID`` object, which ``_sql``'s ``literal_binds`` cannot render —
those statements are pinned by their bind values (``_binds``) instead.
"""

from datetime import date, datetime
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

from app.database import get_db
from app.main import app
from app.models.member_absence import MemberAbsence
from app.models.team import TeamMember
from test_grooming_route import override
from test_sprint_lifecycle import _sql
from test_standup_routes import OMAR, SARAH
from test_standup_routes import _Sess as _Base

URL = "/api/v1/team"
_ID = "{:08d}-0000-4000-8000-000000000000"  # a valid UUID per row number
MEMBER = f"{URL}/members/{SARAH}"
ABSENCE = f"{URL}/absences/{_ID.format(1)}"
NOW = datetime(2026, 12, 24, 9)
NOT_FOUND = f"Team member with id {SARAH} not found"
TAKEN = "Team member with email omar@example.com already exists"
NEW_OMAR = {"name": "Omar Farouk", "email": "omar@example.com"}
HOLIDAY = {"starts_on": "2026-12-25", "ends_on": "2026-12-25", "note": "Christmas"}
INVERTED = {"starts_on": "2026-12-25", "ends_on": "2026-12-24"}
ORDERED = "ends_on must not be before starts_on"  # AbsenceCreate.dates_ordered


class _Sess(_Base):
    def __init__(self, reads=(), dup=False):
        super().__init__(reads)
        self.deletes, self.dup = [], dup

    async def execute(self, stmt):
        res = await super().execute(stmt)
        res.scalar = lambda: 7  # the count query's answer
        return res

    def add(self, obj):
        # What a flush does: numbers the row, stamps created_at.
        if isinstance(obj, (TeamMember, MemberAbsence)):
            obj.id = _ID.format(len(self.adds) + 1)
            obj.created_at = NOW
        self.adds.append(obj)

    def add_all(self, objs):
        for obj in objs:
            self.add(obj)

    async def flush(self):
        self.log.append("flush")
        if self.dup:
            raise IntegrityError("INSERT INTO team_members", {}, Exception("duplicate key"))

    async def rollback(self):
        self.log.append("rollback")

    async def delete(self, obj):
        self.deletes.append(obj)


def _call(method, path, *, reads=(), json=None, dup=False):
    session = _Sess(reads, dup)
    app.dependency_overrides[get_db] = override(session)
    try:
        return TestClient(app).request(method, path, json=json), session
    finally:
        app.dependency_overrides.clear()


def _member(mid=SARAH, name="Sarah Chen"):
    # Built without a session: the flush-time defaults TeamMemberResponse validates
    # (role, capacity_hours_per_sprint, is_available, created_at) are set by hand.
    return TeamMember(
        id=mid,
        name=name,
        email=f"{name.split()[0].lower()}@example.com",
        role="developer",
        capacity_hours_per_sprint=60,
        is_available=True,
        created_at=NOW,
    )


def _absence():
    return MemberAbsence(
        id=_ID.format(1),
        member_id=SARAH,
        starts_on=date(2026, 12, 25),
        ends_on=date(2026, 12, 25),
        note="Christmas",
        created_at=NOW,
    )


def _loc(res):
    return res.json()["detail"][0]["loc"][-1]


def _binds(stmt):
    return stmt.compile().params


# ---- GET /team/members -----------------------------------------------------------


def test_list_pages_after_counting():
    res, session = _call(
        "GET",
        f"{URL}/members?skip=2&limit=3",
        reads=[[7], [_member(), _member(OMAR, "Omar Farouk")]],
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["total"] == 7  # the count's answer, not the page's two rows
    assert [m["name"] for m in body["members"]] == ["Sarah Chen", "Omar Farouk"]
    count_sql, page_sql = (_sql(s) for s in session.stmts)
    assert count_sql == "SELECT count(*) AS count_1 FROM team_members"  # no WHERE, no LIMIT
    assert "ORDER BY team_members.name LIMIT 3 OFFSET 2" in page_sql


def test_list_defaults_to_fifty_from_the_top():
    res, session = _call("GET", f"{URL}/members", reads=[[7], []])
    assert res.status_code == 200, res.text
    assert res.json() == {"members": [], "total": 7}
    assert "ORDER BY team_members.name LIMIT 50 OFFSET 0" in _sql(session.stmts[1])


@pytest.mark.parametrize("query, sql", [("skip=0", "OFFSET 0"), ("limit=1", "LIMIT 1")])
def test_list_takes_the_edges(query, sql):
    res, session = _call("GET", f"{URL}/members?{query}", reads=[[7], [_member()]])
    assert res.status_code == 200, res.text
    assert sql in _sql(session.stmts[1])


@pytest.mark.parametrize(
    "query, key", [("skip=-1", "skip"), ("limit=0", "limit"), ("limit=-5", "limit")]
)
def test_list_bad_paging_is_422_before_the_session(query, key):
    """Master: ``?limit=-1`` / ``?skip=-1`` were Postgres 500s, ``?limit=0`` a 200."""
    res, session = _call("GET", f"{URL}/members?{query}")
    assert res.status_code == 422, res.text
    assert _loc(res) == key
    assert session.stmts == []


# ---- GET /team/members/{id} ------------------------------------------------------


def test_get_member():
    res, session = _call("GET", MEMBER, reads=[[_member()]])
    assert res.status_code == 200, res.text
    assert (res.json()["id"], res.json()["name"]) == (SARAH, "Sarah Chen")
    assert _binds(session.stmts[0]) == {"id_1": UUID(SARAH)}


def test_get_unknown_member_is_404():
    res, session = _call("GET", MEMBER)
    assert res.status_code == 404 and res.json()["detail"] == NOT_FOUND
    assert len(session.stmts) == 1  # the lookup only


def test_bad_member_id_is_422_before_the_session():
    res, session = _call("GET", f"{URL}/members/not-a-uuid")
    assert res.status_code == 422
    assert session.stmts == []


# ---- POST /team/members ----------------------------------------------------------


def test_create_member_flushes_the_schema_defaults():
    res, session = _call("POST", f"{URL}/members", json=NEW_OMAR)
    assert res.status_code == 201, res.text
    body = res.json()
    assert (body["id"], body["email"]) == (_ID.format(1), "omar@example.com")
    assert body["role"] == "developer" and body["capacity_hours_per_sprint"] == 60
    assert body["is_available"] is True
    assert session.log == ["flush"] and len(session.adds) == 1 and session.stmts == []


def test_create_member_with_a_taken_email_is_409():
    res, session = _call("POST", f"{URL}/members", json=NEW_OMAR, dup=True)
    assert res.status_code == 409, res.text
    assert res.json()["detail"] == TAKEN
    assert session.log == ["flush", "rollback"]


@pytest.mark.parametrize(
    "field, value",
    [
        ("name", ""),
        ("email", "not-an-email"),
        ("role", "intern"),
        ("capacity_hours_per_sprint", 81),
    ],
)
def test_create_member_refuses_what_the_schema_refuses(field, value):
    res, session = _call("POST", f"{URL}/members", json={**NEW_OMAR, field: value})
    assert res.status_code == 422, res.text
    assert _loc(res) == field
    assert session.adds == [] and session.stmts == []


# ---- PATCH /team/members/{id} ----------------------------------------------------


def test_patch_changes_only_the_fields_that_were_set():
    res, session = _call("PATCH", MEMBER, json={"role": "qa"}, reads=[[_member()]])
    assert res.status_code == 200, res.text
    assert (res.json()["role"], res.json()["name"]) == ("qa", "Sarah Chen")
    assert session.log == ["flush"]


def test_patch_unknown_member_is_404_and_writes_nothing():
    res, session = _call("PATCH", MEMBER, json={"role": "qa"})
    assert res.status_code == 404 and res.json()["detail"] == NOT_FOUND
    assert len(session.stmts) == 1 and session.log == []


def test_patch_email_conflict_is_409():
    res, session = _call(
        "PATCH", MEMBER, json={"email": "omar@example.com"}, reads=[[_member()]], dup=True
    )
    assert res.status_code == 409, res.text
    assert res.json()["detail"] == TAKEN
    assert session.log == ["flush", "rollback"]


# ---- DELETE /team/members/{id} ---------------------------------------------------


def test_delete_member():
    row = _member()
    res, session = _call("DELETE", MEMBER, reads=[[row]])
    assert res.status_code == 204
    assert session.deletes == [row] and session.log == ["flush"]


def test_delete_unknown_member_is_404_and_deletes_nothing():
    res, session = _call("DELETE", MEMBER)
    assert res.status_code == 404 and res.json()["detail"] == NOT_FOUND
    assert session.deletes == [] and session.log == []


# ---- POST /team/members/{id}/toggle-availability ---------------------------------


def test_toggle_flips_availability():
    res, session = _call("POST", f"{MEMBER}/toggle-availability", reads=[[_member()]])
    assert res.status_code == 200, res.text
    assert res.json()["is_available"] is False
    assert session.log == ["flush"]


def test_toggle_unknown_member_is_404():
    res, session = _call("POST", f"{MEMBER}/toggle-availability")
    assert res.status_code == 404 and res.json()["detail"] == NOT_FOUND
    assert session.log == []


# ---- GET /team/absences ----------------------------------------------------------


def test_list_absences_window():
    res, session = _call(
        "GET", f"{URL}/absences?from=2026-12-01&to=2026-12-31", reads=[[_absence()]]
    )
    assert res.status_code == 200, res.text
    assert res.json()["absences"][0]["note"] == "Christmas"
    sql = _sql(session.stmts[0])
    assert "member_absences.ends_on >= '2026-12-01'" in sql
    assert "member_absences.starts_on <= '2026-12-31'" in sql
    assert sql.endswith("ORDER BY member_absences.starts_on")


def test_list_absences_without_filters_has_no_where():
    res, session = _call("GET", f"{URL}/absences")
    assert res.status_code == 200 and res.json() == {"absences": []}
    assert "WHERE" not in _sql(session.stmts[0])


def test_list_absences_member_filter_binds_the_uuid_object():
    res, session = _call("GET", f"{URL}/absences?member_id={SARAH}")
    assert res.status_code == 200, res.text
    assert _binds(session.stmts[0]) == {"member_id_1": UUID(SARAH)}


# ---- POST /team/absences ---------------------------------------------------------


def test_team_absence_for_everyone_available():
    res, session = _call("POST", f"{URL}/absences", json=HOLIDAY, reads=[[SARAH, OMAR]])
    assert res.status_code == 201, res.text
    body = res.json()["absences"]
    assert [a["member_id"] for a in body] == [SARAH, OMAR]  # one row per answered id
    assert (body[0]["starts_on"], body[0]["note"]) == ("2026-12-25", "Christmas")
    assert "WHERE team_members.is_available IS true" in _sql(session.stmts[0])
    assert session.log == ["flush"]


def test_team_absence_for_named_members_binds_the_uuids():
    res, session = _call(
        "POST", f"{URL}/absences", json={**HOLIDAY, "member_ids": [SARAH]}, reads=[[SARAH]]
    )
    assert res.status_code == 201, res.text
    assert [a["member_id"] for a in res.json()["absences"]] == [SARAH]
    stmt = session.stmts[0]
    assert "team_members.id IN (" in str(stmt.compile())
    assert _binds(stmt) == {"id_1": [UUID(SARAH)]}


def test_team_absence_with_an_empty_list_adds_nobody():
    """``[]`` is not "omitted": the IN branch runs and matches nothing — no rows."""
    res, session = _call("POST", f"{URL}/absences", json={**HOLIDAY, "member_ids": []})
    assert res.status_code == 201, res.text
    assert res.json() == {"absences": []}
    stmt = session.stmts[0]
    assert "team_members.id IN (" in str(stmt.compile())  # not the is_available select
    assert _binds(stmt) == {"id_1": []}
    assert session.adds == [] and session.log == ["flush"]


def test_team_absence_with_an_unknown_member_is_404_and_adds_nothing():
    res, session = _call("POST", f"{URL}/absences", json={**HOLIDAY, "member_ids": [SARAH]})
    assert res.status_code == 404 and res.json()["detail"] == "One or more team members not found"
    assert session.adds == [] and session.log == []


def test_team_absence_with_an_inverted_window_is_422():
    res, session = _call("POST", f"{URL}/absences", json=INVERTED)
    assert res.status_code == 422 and ORDERED in res.text  # the inherited validator
    assert session.stmts == []


# ---- POST /team/members/{id}/absences --------------------------------------------


def test_member_absence():
    res, session = _call(
        "POST", f"{MEMBER}/absences", json={**HOLIDAY, "note": "Sick"}, reads=[[_member()]]
    )
    assert res.status_code == 201, res.text
    body = res.json()
    assert (body["id"], body["member_id"], body["note"]) == (_ID.format(1), SARAH, "Sick")
    assert session.log == ["flush"]


def test_member_absence_for_an_unknown_member_is_404():
    res, session = _call("POST", f"{MEMBER}/absences", json=HOLIDAY)
    assert res.status_code == 404 and res.json()["detail"] == NOT_FOUND
    assert session.adds == [] and session.log == []


def test_member_absence_with_an_inverted_window_is_422_before_the_lookup():
    res, session = _call("POST", f"{MEMBER}/absences", json=INVERTED)
    assert res.status_code == 422 and ORDERED in res.text
    assert session.stmts == []


# ---- DELETE /team/absences/{id} --------------------------------------------------


def test_delete_absence():
    row = _absence()
    res, session = _call("DELETE", ABSENCE, reads=[[row]])
    assert res.status_code == 204
    assert session.deletes == [row] and session.log == ["flush"]


def test_delete_unknown_absence_is_404():
    res, session = _call("DELETE", ABSENCE)
    assert (
        res.status_code == 404
        and res.json()["detail"] == f"Absence with id {_ID.format(1)} not found"
    )
