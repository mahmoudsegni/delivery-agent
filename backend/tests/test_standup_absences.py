"""A member whose dated absence covers today is left out of the standup round.

No network, no DB: ``members_to_prompt`` runs for real against a session whose
queries return canned results in order — the available members, the absences
covering today, the recent sprint ids, the assignee ids of their tasks.
"""

import uuid
from datetime import date

from app.models.member_absence import MemberAbsence
from app.models.team import TeamMember
from app.services import standup_service
from app.services.standup_service import StandupService

TODAY = date(2026, 12, 11)


class FakeResult:
    def __init__(self, scalars=()):
        self._scalars = list(scalars)

    def scalars(self):
        return self

    def all(self):
        return self._scalars


class FakeSession:
    def __init__(self, results):
        self._results = list(results)
        self.statements = []

    async def execute(self, stmt):
        assert self._results, f"unexpected extra query: {stmt}"
        self.statements.append(stmt)
        return self._results.pop(0)


def _member(name):
    return TeamMember(id=str(uuid.uuid4()), name=name, email=f"{name.lower()}@northwind.dev")


def _absence(member_id):
    return MemberAbsence(member_id=member_id, starts_on=TODAY, ends_on=TODAY)


async def _prompt(monkeypatch, *, members, away):
    monkeypatch.setattr(standup_service, "team_today", lambda: TODAY)
    session = FakeSession(
        [
            FakeResult(members),
            FakeResult([_absence(m) for m in away]),
            FakeResult(["sprint-1"]),
            FakeResult([m.id for m in members] + ["someone-else"]),
        ]
    )
    return await StandupService(session).members_to_prompt(), session


async def test_a_member_out_today_is_not_prompted(monkeypatch):
    sarah, jonah, priya = (_member(n) for n in ("Sarah", "Jonah", "Priya"))
    roster, session = await _prompt(monkeypatch, members=[sarah, jonah, priya], away=[jonah.id])
    assert [m.name for m in roster] == ["Sarah", "Priya"]
    # The absence query asks for the team's day on both bounds of the window.
    bounds = session.statements[1].compile().params
    assert sorted(bounds.values()) == [TODAY, TODAY]


async def test_nobody_out_keeps_the_roster(monkeypatch):
    people = [_member(n) for n in ("Sarah", "Jonah", "Priya")]
    roster, _ = await _prompt(monkeypatch, members=people, away=[])
    assert [m.name for m in roster] == ["Sarah", "Jonah", "Priya"]


async def test_everyone_out_prompts_nobody(monkeypatch):
    # The "nobody had work: ask everyone" fallback must not bring them back.
    people = [_member(n) for n in ("Sarah", "Jonah")]
    roster, _ = await _prompt(monkeypatch, members=people, away=[m.id for m in people])
    assert roster == []
