"""Pure tests for the unrefined (no description) and autopilot-skipped categories of grooming_data (issues #143, #190).

No network, no DB: the real ``grooming_data`` runs over the three-result fake session of
test_telegram_commands with in-memory Task rows.
"""

from datetime import datetime, timezone

from app.models.task import Task
from app.services.agent_analysis_service import AgentAnalysisService
from test_telegram_commands import FakeResult, FakeSession

T0 = datetime(2026, 11, 1, 9, 0, tzinfo=timezone.utc)
MEMBER = "11111111-1111-1111-1111-111111111111"


def task(
    title, external_id, *, description=None, points: int | None = 1, born=None, autopilot=None
):
    return Task(
        title=title, status="todo", external_id=external_id, description=description,
        story_points=points, assignee_id=MEMBER, external_created_at=born,
        autopilot_state=autopilot,
    )


async def test_items_without_a_description_are_unrefined_in_place():
    rows = [
        task("Fix search ranking", "4120", description="Ranking drops Storefront results", points=3),
        task("Storefront badges", "4121", points=None),  # unestimated too: unrefined must sit before it
        task("Migrate icons", "4122", description="  \n "),  # whitespace-only counts as none
        task("Purge old export archives nightly", "4130", born=T0),
        task("purge old export archives nightly!", "4140", born=T0.replace(day=2)),  # a duplicate too
    ]
    session = FakeSession([FakeResult(scalar=None), FakeResult(), FakeResult(rows=rows)])
    data = await AgentAnalysisService(session).grooming_data()
    assert data["summary"] == {"stale": 0, "unestimated": 1, "unassigned": 0, "duplicates": 1, "unrefined": 4, "autopilot_skipped": 0}
    assert [i["ref"] for i in data["items"] if i["category"] == "unrefined"] == [
        "#4121", "#4122", "#4130", "#4140",
    ]
    order = [i["category"] for i in data["items"]]
    assert order.index("duplicate") < order.index("unrefined") < order.index("unestimated")


async def test_autopilot_passes_are_listed_after_the_unrefined_rows():
    rows = [
        # Described and pointed: listed under autopilot_skipped only.
        task("Spike: vector search", "4120", description="pgvector vs eeve", autopilot="skipped"),
        task("Storefront badges", "4121", points=None, autopilot="suggested"),  # unestimated too
        task("Rate-limit webhook", "4122", autopilot="dispatched"),  # a proposal / run, not a pass
        task("Migrate icons", "4123", description="Swap the icon set"),
    ]
    session = FakeSession([FakeResult(scalar=None), FakeResult(), FakeResult(rows=rows)])
    data = await AgentAnalysisService(session).grooming_data()
    assert data["summary"]["autopilot_skipped"] == 1
    assert [i["ref"] for i in data["items"] if i["category"] == "autopilot_skipped"] == ["#4120"]
    order = [i["category"] for i in data["items"]]
    assert order.index("unrefined") < order.index("autopilot_skipped") < order.index("unestimated")
