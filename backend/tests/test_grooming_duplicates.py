"""Pure tests for the duplicate-title category of grooming_data (issue #138).

No network, no DB: in-memory Task rows go into ``duplicate_titles``, the real
``grooming_data`` runs over the three-result fake session of test_telegram_commands.
"""

from datetime import datetime, timedelta, timezone

from app.models.task import Task
from app.services.agent_analysis_service import AgentAnalysisService, duplicate_titles
from test_telegram_commands import FakeResult, FakeSession

T0 = datetime(2026, 11, 1, 9, 0, tzinfo=timezone.utc)
DAY = timedelta(days=1)


def task(title: str, born: datetime | None, external_id: str, seen: datetime | None = None) -> Task:
    return Task(
        title=title, status="todo", external_id=external_id, external_created_at=born, created_at=seen
    )


def test_each_copy_is_paired_with_the_oldest_twin():
    original = task("Login page crashes on Safari", T0, "1")
    copy = task("login page crashes on Safari!", T0 + DAY, "2")
    third = task("Login  Page Crashes On Safari", T0 + 2 * DAY, "3")
    # Listed oldest copy first, whatever order the rows arrive in.
    assert duplicate_titles([third, original, copy]) == [(copy, original), (third, original)]


def test_the_trackers_created_date_decides_the_original():
    # Seen by us late, but created in the tracker first: still the original.
    original = task("Fix loyalty rounding in points", T0, "10", seen=T0 + 5 * DAY)
    copy = task("Fix loyalty rounding in points", T0 + 3 * DAY, "11", seen=T0)
    assert duplicate_titles([copy, original]) == [(copy, original)]


def test_short_generic_and_different_titles_are_left_alone():
    rows = [
        task("Dev task", T0, "20"),
        task("dev task", T0 + DAY, "21"),
        task("Fix the login page", T0, "22"),
        task("Fix the logout page", T0, "23"),
    ]
    assert duplicate_titles(rows) == []


def test_an_undated_task_is_the_copy():
    original = task("Purge old export archives nightly", T0, "30")
    undated = Task(title="Purge old export archives nightly", status="backlog", external_id="31")
    assert duplicate_titles([undated, original]) == [(undated, original)]


async def test_grooming_data_counts_duplicates_and_names_what_each_copies():
    original = task("Fix loyalty rounding", T0, "4130")
    copy = task("fix LOYALTY rounding!", T0 + DAY, "4140")
    session = FakeSession([FakeResult(scalar=None), FakeResult(), FakeResult(rows=[copy, original])])
    data = await AgentAnalysisService(session).grooming_data()
    assert data["summary"]["duplicates"] == 1
    [item] = [i for i in data["items"] if i["category"] == "duplicate"]
    assert item["ref"] == "#4140" and item["of"] == "#4130"
