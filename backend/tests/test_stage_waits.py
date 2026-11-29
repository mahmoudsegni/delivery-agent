"""Pure tests for the stage-wait replay — no DB, no fixtures.

These pin the house rules the helper encodes: backfill rows are not
observations, done is terminal, a task's final event has no dwell, and a
status nobody ever left is absent rather than reported as fast.
"""

from datetime import datetime, timedelta

from app.services.dashboard_service import _stage_waits

T0 = datetime(2026, 11, 1)


def ev(task: str, status: str, days: float, source: str = "sync"):
    """A 4-wide (task, to_status, changed_at, source) event row."""
    return (task, status, T0 + timedelta(days=days), source)


def test_p50_and_count_per_stage():
    rows = []
    for task in ("T1", "T2"):
        rows += [
            ev(task, "todo", 0),
            ev(task, "in_progress", 2),
            ev(task, "review", 5),
            ev(task, "done", 6),
        ]
    assert _stage_waits(rows) == [
        {"status": "todo", "p50_days": 2.0, "count": 2},
        {"status": "in_progress", "p50_days": 3.0, "count": 2},
        {"status": "review", "p50_days": 1.0, "count": 2},
    ]


def test_backfill_entering_event_excluded():
    rows = [
        ("T1", "todo", T0, "backfill"),
        ev("T1", "in_progress", 3),
        ev("T1", "review", 5),
        ev("T1", "done", 6),
    ]
    out = _stage_waits(rows)
    # todo's dwell would start at a synthetic timestamp — dropped, not 3d.
    assert [s["status"] for s in out] == ["in_progress", "review"]


def test_done_dwell_never_emitted():
    rows = [
        ev("T1", "review", 0),
        ev("T1", "done", 1),
        ev("T1", "review", 4),  # reopened — 3 days "in" done must not appear
        ev("T1", "done", 5),
    ]
    assert _stage_waits(rows) == [{"status": "review", "p50_days": 1.0, "count": 2}]


def test_single_event_task_ignored():
    assert _stage_waits([ev("T1", "todo", 0)]) == []


def test_final_status_absent_and_canonical_order():
    rows = [
        ev("T1", "todo", 0),
        ev("T1", "in_progress", 2),
        ev("T1", "review", 4),
        ev("T1", "done", 6),
        ev("T2", "todo", 10),
        ev("T2", "blocked", 12),  # final event — blocked never left → no dwell
    ]
    out = _stage_waits(rows)
    assert [s["status"] for s in out] == ["todo", "in_progress", "review"]
    assert out[0] == {"status": "todo", "p50_days": 2.0, "count": 2}


def test_tolerates_the_six_wide_replay_rows():
    # flow_metrics passes the ev_stmt rows straight through: 6 columns.
    rows = [
        ("T1", "todo", T0, "sync", "Fix login", T0),
        ("T1", "in_progress", T0 + timedelta(days=2), "sync", "Fix login", T0),
    ]
    assert _stage_waits(rows) == [
        {"status": "todo", "p50_days": 2.0, "count": 1}
    ]
