"""Pure tests for the review_aging stats (#66): server-side mirror of the #49
frontend split. No DB, no network (test_github_provider philosophy): feed
(created_by_agent, state, created_at, reviewed_at) rows with known timestamps
into proposal_aging and assert medians, ratio and pending counts. Same cases
as frontend/src/lib/proposalAging.test.ts — keep both green together.
"""

from datetime import datetime, timedelta, timezone

from app.mcp_server import proposal_aging

NOW = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)


def row(who: str, state: str, hours_ago: float, wait_hours: float | None = None):
    """Proposal created `hours_ago` before NOW; decided ones reviewed `wait_hours` after creation."""
    created = NOW - timedelta(hours=hours_ago)
    return (
        "northwind-agent" if who == "agent" else None,
        state,
        created,
        created + timedelta(hours=wait_hours) if wait_hours is not None else None,
    )


def test_empty_queue():
    a = proposal_aging([], NOW)
    assert a == {
        "agent": {"decided": 0, "median_wait_hours": None},
        "human": {"decided": 0, "median_wait_hours": None},
        "ratio": None,
        "pending_over_24h": {"agent": 0, "human": 0, "oldest_hours": None},
    }


def test_agent_median_8h_vs_human_4h_gives_ratio_2():
    a = proposal_aging([row("agent", "approved", 100, 8), row("human", "approved", 100, 4)], NOW)
    assert a["agent"]["median_wait_hours"] == 8
    assert a["human"]["median_wait_hours"] == 4
    assert a["ratio"] == 2


def test_pending_over_24h_counted_per_author_plus_oldest():
    a = proposal_aging(
        [
            row("agent", "pending_review", 30),
            row("agent", "pending_review", 61),
            row("human", "pending_review", 48),
            row("human", "pending_review", 5),
        ],
        NOW,
    )
    assert a["pending_over_24h"] == {"agent": 2, "human": 1, "oldest_hours": 61}


def test_even_count_median_averages_middle_pair():
    a = proposal_aging([row("agent", "rejected", 100, 2), row("agent", "executed", 100, 6)], NOW)
    assert a["agent"] == {"decided": 2, "median_wait_hours": 4}


def test_decided_but_unreviewed_excluded_from_medians():
    a = proposal_aging([row("agent", "approved", 40), row("human", "failed", 50, 10)], NOW)
    assert a["agent"]["decided"] == 0
    assert a["human"]["decided"] == 1
    assert a["ratio"] is None


def test_zero_human_median_gives_null_ratio_not_crash():
    assert proposal_aging([row("agent", "approved", 100, 8), row("human", "approved", 100, 0)], NOW)["ratio"] is None
