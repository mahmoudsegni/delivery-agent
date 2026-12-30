"""The tracker sync's write path — ``TaskService.import_from_provider`` and the
helpers it routes through — had no test: the upsert every webhook queues
(#84 / #86 / #130 / #136 / #173 schedule ``sync_tfs_tasks``), the beat's
5-minute poll and the Board's Sync button all land here, and nothing under
``tests/`` named it. ``test_sync_staleness`` covers the watchdog that reads
``SyncState`` after the fact; ``test_webhooks`` stubs ``.delay``.

Pinned: insert vs update on ``external_id``, the changed-fields rule that keeps
``updated`` (and the ``SyncState`` counts) honest, the ``source="sync"`` status
event the Flow page reads, identity-first assignee matching, the by-NAME sprint
follow, the synthesised ``@delivery.local`` emails, the area-path stream — and
one hole found while reading: ``_sync_sprints`` dated a sprint on the
container's UTC day, not the team's (#132's class; ``team_today()``).

No network, no DB, no broker. ``settings`` and ``team_today`` are read as module
globals at call time, so both are replaced ON THE MODULE. The session is a
queue of one row list per ``execute``; its ``flush`` numbers pending ids the
way the insert would — a row built without a session has ``id=None`` until
then, which is exactly the trap the service's own flush-before-mapping
comments name, so the tests read the ids the flush assigned.
"""

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.integrations.task_provider import (
    ExternalSprint,
    ExternalTask,
    ExternalTeamMember,
)
from app.models.sprint import Sprint
from app.models.stream import Stream
from app.models.task import Task
from app.models.task_status_event import TaskStatusEvent
from app.models.team import TeamMember
from app.services import task_service
from app.services.task_service import TaskService
from test_sprint_lifecycle import _sql

TEAM_DAY = date(2031, 1, 10)  # a date no box will reach
AREA = "Northwind\\Retail Platform"
STAMP = datetime(2031, 1, 2, 9, 0, tzinfo=timezone.utc)

# Every mutable column import_from_provider copies, with the external value.
EVERY = dict(
    title="Ship the Storefront cart",
    description="Desc",
    acceptance_criteria="AC",
    status="in_progress",
    priority="high",
    story_points=5,
    estimated_hours=12,
    project_name="Storefront",
    work_item_type="Bug",
    external_state="Committed",
    state_changed_at=STAMP,
    external_changed_at=STAMP,
    external_created_at=STAMP,
    tags="checkout;cart",
    hold_reason="Waiting on Sarah",
)
MUTABLE = tuple(EVERY)
ABBR = {"Sprint": "sp", "TeamMember": "te", "Stream": "st", "Task": "ta"}


class _Provider:
    """Answers from lists and records ``calls`` in order; ``fail`` raises from that read."""

    def __init__(self, tasks=(), sprints=(), roster=(), fail=None):
        self.tasks, self.sprints, self.roster, self.fail = tasks, sprints, roster, fail
        self.calls: list[str] = []

    async def sync_tasks(self):
        self.calls.append("tasks")
        return list(self.tasks)

    async def list_sprints(self):
        self.calls.append("sprints")
        if self.fail == "sprints":
            raise RuntimeError("sprints down")
        return list(self.sprints)

    async def list_team_members(self):
        self.calls.append("roster")
        if self.fail == "roster":
            raise RuntimeError("roster down")
        return list(self.roster)


class _Result:
    """One execute's rows, under every shape the service reads them."""

    def __init__(self, rows):
        self.rows = rows

    def scalars(self):
        return self

    def all(self):
        return list(self.rows)

    def scalar_one_or_none(self):
        return self.rows[0] if self.rows else None


class _Sess:
    """One row list per ``execute``, popped in order; ``flush`` numbers pending ids."""

    def __init__(self, reads):
        self.reads, self.added, self.stmts = list(reads), [], []
        self.flushes, self.commits, self.n = 0, 0, defaultdict(int)

    async def execute(self, stmt):
        self.stmts.append(stmt)
        assert self.reads, "no read queued: the service ran one more statement"
        return _Result(self.reads.pop(0))

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        self.flushes += 1
        for obj in self.added:
            if obj.id is None:
                kind = type(obj).__name__
                obj.id = f"{ABBR.get(kind, kind.lower())}-{self.n[kind]}"
                self.n[kind] += 1

    async def commit(self):
        self.commits += 1


def _rig(monkeypatch, reads, area=AREA):
    session = _Sess(reads)
    monkeypatch.setattr(task_service, "settings", SimpleNamespace(tfs_area_path=area))
    monkeypatch.setattr(task_service, "team_today", lambda: TEAM_DAY, raising=False)
    return session


def _ext(n, **over):
    return ExternalTask(external_id=str(n), **{"title": f"Item {n}", **over})


def _task(ext, **over):
    """The local row a previous sync would have produced for ``ext``."""
    row = Task(
        **{f: getattr(ext, f) for f in MUTABLE},
        external_id=ext.external_id,
        source="tfs",
    )
    row.id = f"ta-{ext.external_id}"
    for field, value in over.items():
        setattr(row, field, value)
    return row


def _es(name, start=None, end=None):
    return ExternalSprint(name=name, path=f"Northwind\\{name}", start_date=start, end_date=end)


def _member(ext_id, name, **over):
    return ExternalTeamMember(external_id=ext_id, name=name, **over)


def _sprints_added(session):
    return [o for o in session.added if isinstance(o, Sprint)]


# --- import_from_provider -----------------------------------------------------


async def test_insert_copies_every_column_stamps_source_and_links(monkeypatch):
    ext = _ext(1, **EVERY, sprint_name="Sprint 2401", assignee_external_id="id-sc")
    provider = _Provider(
        [ext],
        [_es("Sprint 2401", TEAM_DAY - timedelta(days=3), TEAM_DAY + timedelta(days=11))],
        [_member("id-sc", "Sarah Chen")],
    )
    session = _rig(monkeypatch, [[], None, [], [], [], []])
    result = await TaskService(session).import_from_provider(provider, source_label="tfs")

    (task,) = result["inserted"]
    assert result["updated"] == []
    assert [getattr(task, f) for f in MUTABLE] == list(EVERY.values())
    assert (task.external_id, task.source) == ("1", "tfs")
    assert task.last_synced_at is not None
    # Both links go through the mappings, so they hold the ids the flushes assigned.
    assert task.sprint_id == "sp-0" and task.assignee_id == "te-0"
    assert provider.calls == ["tasks", "sprints", "roster"]
    assert session.flushes == 4  # sprints, the new stream, members, the insert
    assert session.commits == 0  # the caller commits (the route, the beat task)


async def test_update_moves_only_changed_fields_and_logs_the_sync_event(monkeypatch):
    moved = _task(_ext(1, title="Old title"))
    titled = _task(_ext(2, title="Old title"))
    same = _task(_ext(3))
    provider = _Provider(
        [_ext(1, title="New title", status="in_progress"), _ext(2, title="New title"), _ext(3)]
    )
    session = _rig(monkeypatch, [[moved, titled, same], []])
    result = await TaskService(session).import_from_provider(provider)

    assert result["inserted"] == [] and result["updated"] == [moved, titled]
    assert _sql(session.stmts[0]).endswith("WHERE tasks.external_id IS NOT NULL")
    assert (moved.status, moved.title) == ("in_progress", "New title")
    assert moved.last_synced_at is not None and titled.last_synced_at is not None
    events = [o for o in session.added if isinstance(o, TaskStatusEvent)]
    assert len(events) == 1  # a title-only change logs nothing
    (event,) = events
    assert event.task_id == moved.id
    assert (event.from_status, event.to_status, event.source) == ("backlog", "in_progress", "sync")
    assert event.changed_by is None
    assert same.title == "Item 3" and same.last_synced_at is None
    assert session.flushes == 1


@pytest.mark.parametrize(
    "field, value, rearmed",
    [
        ("description", "Clear now", True),
        ("title", "Renamed", True),
        ("story_points", 5, True),
        ("priority", "high", False),
        ("status", "in_progress", False),
    ],
    ids=["description", "title", "story_points", "priority", "status"],
)
async def test_sync_rearms_a_skipped_item_only_when_a_triage_input_moves(
    monkeypatch, field, value, rearmed
):
    row = _task(_ext(1), autopilot_state="skipped")
    provider = _Provider([_ext(1, **{field: value})])
    session = _rig(monkeypatch, [[row], []])
    result = await TaskService(session).import_from_provider(provider)

    assert result["updated"] == [row]
    assert row.autopilot_state == (None if rearmed else "skipped")


async def test_unchanged_rows_touch_nothing(monkeypatch):
    provider = _Provider([_ext(1)])
    session = _rig(monkeypatch, [[_task(_ext(1))], []])
    result = await TaskService(session).import_from_provider(provider)

    assert result == {"inserted": [], "updated": []}
    assert session.added == [] and session.flushes == 0


async def test_assignee_identity_wins_then_name_and_an_unknown_one_keeps_local(monkeypatch):
    keeps = _task(_ext(3), assignee_id="m-local")
    promote = _task(_ext(4))
    provider = _Provider(
        [
            _ext(1, assignee_external_id="id-omar", assignee_name="Sarah Chen"),
            _ext(2, assignee_name="  SARAH CHEN "),
            _ext(3, assignee_external_id="id-nobody", assignee_name="Nobody Here"),
            _ext(4, assignee_name="Omar Hadda"),
            _ext(5, assignee_name="Ghost"),
        ],
        roster=[_member("id-omar", "Omar Hadda")],
    )
    # The flushed member is visible to the name map the way a real session would see it.
    session = _rig(
        monkeypatch, [[], [], [keeps, promote], [("m-sarah", "Sarah Chen"), ("te-0", "Omar Hadda")]]
    )
    result = await TaskService(session).import_from_provider(provider)

    by_ext = {t.external_id: t for t in result["inserted"]}
    assert by_ext["1"].assignee_id == "te-0"  # identity beats a name that maps to Sarah
    assert by_ext["2"].assignee_id == "m-sarah"  # padded upper-case falls back through the map
    assert by_ext["5"].assignee_id is None  # unknown on INSERT
    assert keeps.assignee_id == "m-local" and keeps not in result["updated"]
    assert promote.assignee_id == "te-0" and result["updated"] == [promote]
    assert session.flushes == 2


async def test_sprint_follows_the_tracker_only_when_it_names_one(monkeypatch):
    moved = _task(_ext(1), sprint_id="sp-old")
    stays = _task(_ext(2), sprint_id="sp-local")
    provider = _Provider(
        [_ext(1, sprint_name="Sprint 2402"), _ext(2)],
        [_es("Sprint 2401"), _es("Sprint 2402")],
    )
    stream = Stream(id="st-1", name="Retail Platform")
    session = _rig(monkeypatch, [[], [stream], [moved, stays], []])  # empty roster: no read
    result = await TaskService(session).import_from_provider(provider)

    assert _sql(session.stmts[0]).endswith("IN ('Sprint 2402')")
    assert moved.sprint_id == "sp-0" and result["updated"] == [moved]
    # A local-only move is undone by the next sync only when the tracker names a sprint.
    assert stays.sprint_id == "sp-local"


# --- _sync_sprints ------------------------------------------------------------


async def test_sync_sprints_materialises_only_iterations_with_work(monkeypatch):
    provider = _Provider(sprints=[_es("Sprint A"), _es("Sprint B"), _es("Sprint C")])
    tasks = [_ext(1, sprint_name="Sprint C"), _ext(2, sprint_name="Sprint A")]
    session = _rig(monkeypatch, [[], [Stream(id="st-1", name="Retail Platform")]])
    mapping = await TaskService(session)._sync_sprints(provider, tasks)

    sprints = _sprints_added(session)
    assert [s.name for s in sprints] == ["Sprint A", "Sprint C"]  # the provider's order
    assert _sql(session.stmts[0]).endswith("IN ('Sprint A', 'Sprint C')")
    assert mapping == {"Sprint A": "sp-0", "Sprint C": "sp-1"}
    assert all(s.stream_id == "st-1" for s in sprints)  # the area path's stream
    assert provider.calls == ["sprints"] and session.flushes == 1


async def test_sync_sprints_dates_a_sprint_on_the_team_day(monkeypatch):
    listed = [
        _es("Over", TEAM_DAY - timedelta(days=14), TEAM_DAY - timedelta(days=1)),
        _es("Now", TEAM_DAY - timedelta(days=5), TEAM_DAY + timedelta(days=5)),
        _es("Ends Today", TEAM_DAY - timedelta(days=7), TEAM_DAY),
        _es("Later", TEAM_DAY + timedelta(days=1), TEAM_DAY + timedelta(days=14)),
        _es("Undated"),
    ]
    provider = _Provider(sprints=listed)
    tasks = [_ext(i, sprint_name=s.name) for i, s in enumerate(listed)]
    session = _rig(monkeypatch, [[], [Stream(id="st-1", name="Retail Platform")]])
    await TaskService(session)._sync_sprints(provider, tasks)

    by_name = {s.name: s for s in _sprints_added(session)}
    assert by_name["Over"].status == "completed"
    assert by_name["Now"].status == "active"
    assert by_name["Ends Today"].status == "active"  # `end < today` is strict
    assert by_name["Later"].status == "planning"
    undated = by_name["Undated"]  # a nominal two-week window from the team's day
    assert (undated.start_date, undated.end_date, undated.status) == (
        TEAM_DAY,
        TEAM_DAY + timedelta(days=14),
        "active",
    )


async def test_sync_sprints_re_dates_existing_rows_and_fills_a_missing_stream(monkeypatch):
    old = TEAM_DAY - timedelta(days=60)
    a = Sprint(
        id="sp-a", name="A", start_date=old, end_date=old, status="completed", stream_id="st-other"
    )
    b = Sprint(id="sp-b", name="B", start_date=old, end_date=old, status="active", stream_id=None)
    provider = _Provider(
        sprints=[
            _es("A", TEAM_DAY - timedelta(days=3), TEAM_DAY + timedelta(days=11)),
            _es("B", TEAM_DAY - timedelta(days=20), TEAM_DAY - timedelta(days=1)),
        ]
    )
    tasks = [_ext(1, sprint_name="A"), _ext(2, sprint_name="B")]
    session = _rig(monkeypatch, [[a, b], None])
    mapping = await TaskService(session)._sync_sprints(provider, tasks)

    assert _sprints_added(session) == []  # mutated, never re-added
    # The tracker owns its sprints: its dates win over a locally completed status.
    assert (a.status, a.start_date) == ("active", TEAM_DAY - timedelta(days=3))
    assert a.stream_id == "st-other" and b.stream_id == "st-0"  # a None stream is filled
    assert b.status == "completed"
    assert mapping == {"A": "sp-a", "B": "sp-b"}


async def test_sync_sprints_leaves_a_cancelled_sprint_cancelled(monkeypatch):
    # Cancelled is the Sprint page's terminal status: the tracker's dates still
    # win, but a sprint someone cancelled does not come back as active.
    old = TEAM_DAY - timedelta(days=60)
    c = Sprint(
        id="sp-c", name="C", start_date=old, end_date=old, status="cancelled", stream_id="st-0"
    )
    provider = _Provider(
        sprints=[_es("C", TEAM_DAY - timedelta(days=3), TEAM_DAY + timedelta(days=11))]
    )
    tasks = [_ext(1, sprint_name="C")]
    session = _rig(monkeypatch, [[c], None])
    await TaskService(session)._sync_sprints(provider, tasks)
    assert (c.status, c.start_date) == ("cancelled", TEAM_DAY - timedelta(days=3))


async def test_sync_sprints_is_best_effort(monkeypatch):
    session = _rig(monkeypatch, [])
    provider = _Provider(sprints=[_es("Sprint A")])
    assert await TaskService(session)._sync_sprints(provider, [_ext(1), _ext(2)]) == {}
    assert provider.calls == [] and session.stmts == []  # nothing wanted: never asked

    provider = _Provider(fail="sprints")
    assert await TaskService(session)._sync_sprints(provider, [_ext(1, sprint_name="X")]) == {}
    assert provider.calls == ["sprints"] and session.stmts == []

    provider = _Provider(sprints=[_es("Sprint A")])
    assert await TaskService(session)._sync_sprints(provider, [_ext(1, sprint_name="X")]) == {}
    assert session.stmts == []  # listed, but none of the wanted ones


# --- _sync_team_members / _synth_email ----------------------------------------


async def test_sync_team_members_creates_from_the_roster_with_unique_emails(monkeypatch):
    provider = _Provider(
        roster=[
            _member("a1b2c3d4-1111", "Jan Klein", unique_name="northwind\\jklein"),
            _member("id-sc", "Sarah Chen"),
            _member("id-long", "L" * 150, capacity_hours_per_sprint=20),
        ]
    )
    session = _rig(monkeypatch, [[], ["JKLEIN@delivery.local"]])  # the set is lowercased
    mapping = await TaskService(session)._sync_team_members(provider)

    members = [o for o in session.added if isinstance(o, TeamMember)]
    assert [m.email for m in members] == [
        "jklein.a1b2c3d4@delivery.local",  # a taken address gets the identity id
        "sarahchen@delivery.local",
        "l" * 150 + "@delivery.local",
    ]
    assert members[0].name == "Jan Klein" and members[1].role == "developer"
    # Never SET, so the INSERT leaves it to the column default (60); an explicit
    # None would be a NOT NULL violation on a real session.
    assert "capacity_hours_per_sprint" not in vars(members[1])
    assert members[2].capacity_hours_per_sprint == 20 and len(members[2].name) == 100
    assert mapping == {"a1b2c3d4-1111": "te-0", "id-sc": "te-1", "id-long": "te-2"}
    assert "WHERE team_members.external_id IS NOT NULL" in _sql(session.stmts[0])
    assert _sql(session.stmts[1]) == "SELECT team_members.email FROM team_members"
    assert session.flushes == 1


async def test_sync_team_members_follows_renames_and_keeps_a_local_capacity(monkeypatch):
    def local(mid, ext_id, name, capacity):
        m = TeamMember(name=name, email=f"{mid}@delivery.local", external_id=ext_id)
        m.id, m.capacity_hours_per_sprint = mid, capacity
        return m

    renamed, seven, twenty = (
        local("m-1", "id-1", "Old Name", 42),
        local("m-2", "id-2", "Seven", 7),
        local("m-3", "id-3", "Twenty", 7),
    )
    provider = _Provider(
        roster=[
            _member("id-1", "Renamed Person"),
            _member("id-2", "Seven", capacity_hours_per_sprint=0),
            _member("id-3", "Twenty", capacity_hours_per_sprint=20),
        ]
    )
    session = _rig(monkeypatch, [[renamed, seven, twenty], []])
    mapping = await TaskService(session)._sync_team_members(provider)

    assert renamed.name == "Renamed Person"
    assert renamed.capacity_hours_per_sprint == 42  # None keeps the local value
    assert seven.capacity_hours_per_sprint == 7  # 0 counts as absent too
    assert twenty.capacity_hours_per_sprint == 20  # a real one overwrites
    assert session.added == []
    assert mapping == {"id-1": "m-1", "id-2": "m-2", "id-3": "m-3"}


async def test_sync_team_members_skips_empty_or_failing_rosters(monkeypatch):
    session = _rig(monkeypatch, [])
    provider = _Provider()
    assert await TaskService(session)._sync_team_members(provider) == {}

    provider = _Provider(fail="roster")
    assert await TaskService(session)._sync_team_members(provider) == {}
    assert provider.calls == ["roster"] and session.stmts == []


@pytest.mark.parametrize(
    "member, taken, email",
    [
        (
            _member("id-1", "Jan Klein", unique_name="northwind\\jklein"),
            set(),
            "jklein@delivery.local",
        ),
        (_member("id-1", "Sarah Chen"), set(), "sarahchen@delivery.local"),
        (_member("abcd1234-9999", "   "), set(), "userabcd1234@delivery.local"),
        (_member("id-1", "sarah@contoso.example"), set(), "sarah@delivery.local"),
        (
            _member("a1b2c3d4-1111", "Jan Klein", unique_name="northwind\\jklein"),
            {"jklein@delivery.local"},
            "jklein.a1b2c3d4@delivery.local",
        ),
    ],
    ids=["login-leaf", "plain-name", "blank-name", "address-cut", "collision"],
)
def test_synth_email_shapes(member, taken, email):
    assert TaskService._synth_email(member, taken) == email


# --- _external_stream_id / _assignee_name_map ---------------------------------


async def test_external_stream_id_is_the_area_paths_leaf(monkeypatch):
    session = _rig(monkeypatch, [], area="")
    assert await TaskService(session)._external_stream_id() is None
    session = _rig(monkeypatch, [], area="Northwind\\Retail Platform\\")
    assert await TaskService(session)._external_stream_id() is None  # no leaf
    assert session.stmts == []

    found = Stream(id="st-1", name="Retail Platform")
    session = _rig(monkeypatch, [[found]], area="'Northwind\\Retail Platform'")  # quotes stripped
    assert await TaskService(session)._external_stream_id() == "st-1"
    assert session.added == [] and session.flushes == 0

    session = _rig(monkeypatch, [None], area="'Northwind\\Retail Platform'")
    assert await TaskService(session)._external_stream_id() == "st-0"
    (stream,) = session.added
    assert stream.name == "Retail Platform"
    assert stream.description == "Synced from area path Northwind\\Retail Platform"
    assert session.flushes == 1


async def test_assignee_name_map_is_stripped_and_lowercased(monkeypatch):
    rows = [("m1", "  Sarah Chen "), ("m2", "Omar Hadda"), ("m3", None)]
    session = _rig(monkeypatch, [rows])
    mapping = await TaskService(session)._assignee_name_map()

    assert mapping == {"sarah chen": "m1", "omar hadda": "m2"}
    assert _sql(session.stmts[0]) == "SELECT team_members.id, team_members.name FROM team_members"
