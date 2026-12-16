"""Pure tests for ``/off`` from chat (issue #148): no network, no DB.

The parser runs on a fixed team day; ``record_time_off`` runs against a canned
session (each ``execute`` pops the next row list) with ``mark_member_skipped`` a
recorder — so "recorded" means "the row was added, committed and the reply says
so", never "Postgres answered". The three transports' branches are tested beside
their ``/skip`` cases (test_telegram_commands / test_slack_webhook / test_webex_webhook).
"""

from datetime import date
from types import SimpleNamespace
from uuid import UUID

import pytest

from app.models.team import TeamMember
from app.services import team_service
from app.services.standup_service import StandupService
from app.services.team_service import OFF_USAGE, TeamService, parse_off_args

TODAY = date(2026, 12, 16)  # Wed — the team's day, whatever the container's clock says
MEMBER_ID = UUID("11111111-2222-3333-4444-555555555555")
SARAH = TeamMember(id=str(MEMBER_ID), name="Sarah Chen", email="sarah@northwind.dev")
SKIPPED_LINE = "You're marked out for today's standup — no more nudges 🏖"
NO_ROUND = "No open standup round right now."
READS_IT = "Capacity, standup prompts and the morning brief read it."


class _Session:
    """AsyncSession stand-in: each ``execute`` pops the next canned row list; commits counted."""

    def __init__(self, *results):
        self.results = list(results)
        self.added: list = []
        self.commits = 0

    async def execute(self, stmt):
        canned = self.results.pop(0)  # IndexError = one query too many
        return SimpleNamespace(
            scalars=lambda: SimpleNamespace(all=lambda: list(canned)),
            scalar_one_or_none=lambda: canned[0] if canned else None,
        )

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        pass

    async def commit(self):
        self.commits += 1


async def _record(monkeypatch, session, args, *, skip_reply=SKIPPED_LINE):
    """``record_time_off`` with ``mark_member_skipped`` a recorder; returns ``(reply, calls)``."""
    calls = []

    async def _skip(self, member, reason):
        calls.append((member, reason))
        return skip_reply

    monkeypatch.setattr(StandupService, "mark_member_skipped", _skip)
    return await TeamService(session).record_time_off(SARAH, args), calls


@pytest.fixture(autouse=True)
def _teams_day(monkeypatch):
    monkeypatch.setattr(team_service, "team_today", lambda: TODAY)


# --- the parser -----------------------------------------------------------------


def test_a_bare_date_is_one_day_with_no_note():
    assert parse_off_args("2026-12-18", TODAY) == (date(2026, 12, 18), date(2026, 12, 18), "")


def test_today_and_tomorrow_are_the_teams_day():
    assert parse_off_args("today", TODAY) == (TODAY, TODAY, "")
    assert parse_off_args("Tomorrow", TODAY) == (date(2026, 12, 17), date(2026, 12, 17), "")


def test_a_range_and_its_note():
    assert parse_off_args("2026-12-18 2026-12-20 Eid visit", TODAY) == (
        date(2026, 12, 18),
        date(2026, 12, 20),
        "Eid visit",
    )


def test_a_note_may_start_with_a_word_that_is_not_a_date():
    assert parse_off_args("tomorrow sick", TODAY) == (date(2026, 12, 17), date(2026, 12, 17), "sick")
    assert parse_off_args("today out until further notice", TODAY)[2] == "out until further notice"


@pytest.mark.parametrize(
    ("args", "fragment"),
    [
        ("", OFF_USAGE),
        ("friday", "'friday' is not a date"),
        ("2026-13-45", "'2026-13-45' is not a date"),
        ("2026-12-15", "2026-12-15 is in the past"),
        ("2026-12-18 2026-12-17", "The end date is before 2026-12-18."),
    ],
)
def test_the_errors_are_replies(args, fragment):
    with pytest.raises(ValueError) as caught:
        parse_off_args(args, TODAY)
    assert fragment in str(caught.value)
    assert str(caught.value).endswith(OFF_USAGE)


# --- the service ----------------------------------------------------------------


async def test_records_the_range_and_names_what_reads_it(monkeypatch):
    session = _Session([], [SARAH])  # no duplicate, then create_absence's member lookup
    reply, skips = await _record(monkeypatch, session, "2026-12-18 2026-12-20 Eid visit")
    assert reply == f"🗓️ Time off recorded: Fri 18 Dec – Sun 20 Dec — Eid visit. {READS_IT}"
    [row] = session.added
    assert (row.member_id, row.starts_on, row.ends_on, row.note) == (
        MEMBER_ID,
        date(2026, 12, 18),
        date(2026, 12, 20),
        "Eid visit",
    )
    assert session.commits == 1  # the bot's task session commits nowhere else
    assert skips == []  # a future range touches no standup round


async def test_a_bare_today_records_one_day_without_a_note(monkeypatch):
    session = _Session([], [SARAH])
    reply, skips = await _record(monkeypatch, session, "today")
    assert reply == f"🗓️ Time off recorded: Wed 16 Dec. {READS_IT} Today's standup: skipped, no nudge."
    [row] = session.added
    assert (row.starts_on, row.ends_on, row.note) == (TODAY, TODAY, None)
    assert skips == [(SARAH, "time off")]  # the bare default reason


async def test_a_range_covering_today_also_skips_the_standup(monkeypatch):
    session = _Session([], [SARAH])
    reply, skips = await _record(monkeypatch, session, "today sick")
    assert reply == f"🗓️ Time off recorded: Wed 16 Dec — sick. {READS_IT} Today's standup: skipped, no nudge."
    assert skips == [(SARAH, "sick")]


async def test_today_without_an_open_round_carries_no_skip_suffix(monkeypatch):
    session = _Session([], [SARAH])
    reply, skips = await _record(monkeypatch, session, "today", skip_reply=NO_ROUND)
    assert reply == f"🗓️ Time off recorded: Wed 16 Dec. {READS_IT}"
    assert skips == [(SARAH, "time off")]  # asked — there was just no round


async def test_an_exact_duplicate_is_refused(monkeypatch):
    session = _Session([SimpleNamespace(starts_on=date(2026, 12, 17), ends_on=date(2026, 12, 17))])
    reply, skips = await _record(monkeypatch, session, "tomorrow")
    assert reply == "🗓️ Already on record: Thu 17 Dec."
    assert session.added == [] and session.commits == 0 and skips == []
    assert not session.results  # get_member never queried


async def test_bad_args_answer_the_usage_and_touch_nothing(monkeypatch):
    session = _Session()  # any query would IndexError
    reply, skips = await _record(monkeypatch, session, "friday")
    assert reply == f"'friday' is not a date. {OFF_USAGE}"
    assert session.added == [] and session.commits == 0 and skips == []
