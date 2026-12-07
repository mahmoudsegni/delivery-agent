"""One definition of "the active sprint" (issue #98).

Five lookups answered it three different ways; now they all route through
``SprintService.get_active_sprint``. The first test checks the emitted SQL —
the most recently started sprint wins, deterministically. The second checks
that no copy of the lookup grows back.
"""

import inspect

from sqlalchemy.dialects import postgresql

from test_burndown import code_only

from app.agents.tools import DatabaseTools
from app.integrations import telegram_bot
from app.services.dashboard_service import DashboardService
from app.services.sprint_service import SprintService


class _Result:
    def scalar_one_or_none(self):
        return None


class _Session:
    def __init__(self):
        self.stmts = []

    async def execute(self, stmt):
        self.stmts.append(stmt)
        return _Result()


async def test_active_sprint_is_the_most_recently_started():
    session = _Session()
    await SprintService(session).get_active_sprint()
    sql = " ".join(
        str(
            session.stmts[0].compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
        ).split()
    )
    assert "WHERE sprints.status = 'active'" in sql
    assert "ORDER BY sprints.start_date DESC, sprints.end_date DESC LIMIT 1" in sql


def test_every_lookup_goes_through_the_one_definition():
    copies = {
        "DatabaseTools.get_sprint_status": DatabaseTools.get_sprint_status,
        "telegram_bot._fetch_team_load": telegram_bot._fetch_team_load,
        "telegram_bot.handle_update": telegram_bot.handle_update,
        "DashboardService._resolve_sprint": DashboardService._resolve_sprint,
    }
    for name, fn in copies.items():
        src = code_only(inspect.getsource(fn))
        assert "Sprint.status" not in src, f"{name} grew its own active-sprint lookup"
        assert "get_active_sprint" in src, f"{name} does not resolve through SprintService"
