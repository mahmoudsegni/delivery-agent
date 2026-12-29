"""The weekly sprint report (issue #164): the week's numbers, one message.

No network, no DB. A queue-backed session answers the four reads in order —
the sprint lookup, the done counts, the agent share, the review rows — the
blocker detector is replaced at its class and the decision queue at its name
on the report module; the task runs inline with ``create_task_session`` and
``push_text`` replaced. The beat gate is import-time and the suite never
reloads celery_app, so only the default (off) is pinned here.
"""

import logging
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

from sqlalchemy.dialects import postgresql

from app.config import settings
from app.models.sprint import Sprint
from app.models.task import Task
from app.services import sprint_report_service as svc
from app.tasks import brief_tasks, celery_app

UNTIL = datetime(2026, 12, 18, 9, 0, tzinfo=timezone.utc)  # a Friday, 09:00Z
THIS_START, LAST_START = "2026-12-11 09:00:00+00:00", "2026-12-04 09:00:00+00:00"


class _Sess:
    """Answers ``execute`` from a queue — one value per read, every statement kept."""

    def __init__(self, *reads):
        self.reads = list(reads)
        self.stmts = []

    async def execute(self, stmt):
        self.stmts.append(stmt)
        rows = self.reads.pop(0)
        return SimpleNamespace(
            one=lambda: rows,
            all=lambda: rows if isinstance(rows, list) else [rows],
            scalar_one_or_none=lambda: rows if rows is None or isinstance(rows, Sprint) else None,
        )


def _sql(stmt) -> str:
    return str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


def _sprint(start=date(2026, 12, 8), end=date(2026, 12, 19), goal="Checkout in production"):
    return Sprint(
        name="Checkout Sprint", goal=goal, start_date=start, end_date=end, status="active"
    )


def _stuck(*days_ago):
    return [
        (Task(id=f"t{i}", external_id=f"TP00{i}", title=f"Item {i}"), UNTIL - timedelta(days=d))
        for i, d in enumerate(days_ago, 1)
    ]


# queue: the decision queue as (escalated, hours waiting) — one escalated, the oldest 30h
def _wire(monkeypatch, blockers=1, queue=((True, 30), (False, 5), (False, 1), (False, 9))):
    async def _detect(self):
        return {"blockers": [{"description": f"blocker {i}"} for i in range(blockers)]}

    async def _items(db):
        return [
            SimpleNamespace(escalated=esc, created_at=UNTIL - timedelta(hours=h))
            for esc, h in queue
        ]

    monkeypatch.setattr(svc.AgentAnalysisService, "detect_blockers_data", _detect)
    monkeypatch.setattr(svc, "decision_items", _items)


async def _rows(db, monkeypatch, blockers=1):
    _wire(monkeypatch, blockers)
    return await svc.sprint_report_rows(db, until=UNTIL)


class _Ctx:
    """The task-session context: ``create_task_session`` replaced, ``sess`` handed straight back."""

    def __init__(self, sess):
        self.sess = sess

    async def __aenter__(self):
        return self.sess

    async def __aexit__(self, *exc):
        return False


def _wire_task(monkeypatch, db):
    monkeypatch.setattr(brief_tasks, "create_task_session", lambda: _Ctx(db))


async def test_the_window_counts_this_week_and_last_and_skips_backfill(monkeypatch):
    db = _Sess(_sprint(), SimpleNamespace(this_week=5, last_week=3), (5, 2), _stuck(1, 4))
    rows = await _rows(db, monkeypatch)
    sql = _sql(db.stmts[1])  # after the sprint lookup
    assert "to_status = 'done'" in sql and "source != 'backfill'" in sql
    assert (
        f"changed_at >= '{LAST_START}'" in sql and "changed_at < '2026-12-18 09:00:00+00:00'" in sql
    )
    assert f"FILTER (WHERE task_status_events.changed_at >= '{THIS_START}')" in sql  # this week
    assert f"FILTER (WHERE task_status_events.changed_at < '{THIS_START}')" in sql  # last week
    assert (rows["done_this_week"], rows["done_last_week"]) == (5, 3)


async def test_agent_share_counts_only_the_week_s_finished_tasks(monkeypatch):
    db = _Sess(_sprint(), SimpleNamespace(this_week=5, last_week=3), (5, 2), _stuck())
    rows = await _rows(db, monkeypatch)
    sql = _sql(db.stmts[2])
    assert "agent_runs.status = 'merged'" in sql and "EXISTS" in sql
    assert "tasks.id IN (SELECT DISTINCT task_status_events.task_id" in sql
    assert f"changed_at >= '{THIS_START}'" in sql and "source != 'backfill'" in sql
    assert (rows["finished_tasks"], rows["agent_done_tasks"], rows["agent_share"]) == (5, 2, 40.0)


async def test_nothing_finished_leaves_the_share_none(monkeypatch):
    db = _Sess(None, SimpleNamespace(this_week=0, last_week=0), (0, 0), [])
    rows = await _rows(db, monkeypatch)
    assert rows["sprint"] is None and rows["agent_share"] is None
    assert "no active sprint" in svc.render_sprint_report(rows)
    assert "Agent-merged: 0 of 0 finished\n" in svc.render_sprint_report(rows)
    db = _Sess(_sprint(), SimpleNamespace(this_week=2, last_week=0), (3, 0), [])
    rows = await _rows(db, monkeypatch)
    assert rows["agent_share"] == 0.0  # finished > 0, none agent-merged: "0.0%", not a blank
    assert "Agent-merged: 0 of 3 finished (0.0%)" in svc.render_sprint_report(rows)


async def test_the_sprint_line_counts_days_off_the_team_calendar(monkeypatch):
    monkeypatch.setattr(
        settings, "beat_timezone", "Pacific/Pago_Pago"
    )  # UTC-11: 09:00Z is yesterday
    db = _Sess(_sprint(), SimpleNamespace(this_week=1, last_week=0), (1, 0), [])
    rows = await _rows(db, monkeypatch)
    assert (rows["sprint"]["day"], rows["sprint"]["of"], rows["sprint"]["ended_days_ago"]) == (
        10,
        12,
        0,
    )
    assert "Checkout Sprint (day 10 of 12)" in svc.render_sprint_report(rows)
    assert "Goal: Checkout in production" in svc.render_sprint_report(rows)
    db = _Sess(
        _sprint(end=date(2026, 12, 16)), SimpleNamespace(this_week=1, last_week=0), (1, 0), []
    )
    rows = await _rows(db, monkeypatch)
    assert rows["sprint"]["ended_days_ago"] == 1  # the team day is still Dec 17 here
    assert "Checkout Sprint (ended 1d ago)" in svc.render_sprint_report(rows)


async def test_rows_carry_the_review_list_the_blockers_and_the_queue(monkeypatch):
    monkeypatch.setattr(settings, "review_aging_days", 2)
    db = _Sess(_sprint(), SimpleNamespace(this_week=5, last_week=3), (5, 2), _stuck(1, 2, 4))
    rows = await _rows(db, monkeypatch, blockers=5)
    sql = _sql(
        db.stmts[3]
    )  # the watchdog's own statement: latest move INTO review, per item still there
    assert "max(task_status_events.changed_at)" in sql
    assert "tasks.status = 'review' AND task_status_events.to_status = 'review'" in sql
    assert (rows["review_threshold_days"], rows["review_stuck"]) == (2, 2)  # 2d counts: "2+d"
    assert rows["review_oldest_days"] == 4  # 4.0 days, oldest first; the 1-day row is under
    assert (rows["blockers_total"], rows["blockers"]) == (
        5,
        ["blocker 0", "blocker 1", "blocker 2"],
    )
    assert (rows["waiting"], rows["waiting_escalated"], rows["waiting_oldest_hours"]) == (4, 1, 30)


def test_render_carries_every_number():
    rows = {
        "until": UNTIL,
        "sprint": {
            "name": "Checkout Sprint",
            "goal": None,
            "day": 11,
            "of": 12,
            "ended_days_ago": 0,
        },
        "done_this_week": 5,
        "done_last_week": 3,
        "finished_tasks": 5,
        "agent_done_tasks": 2,
        "agent_share": 40.0,
        "review_threshold_days": 2,
        "review_stuck": 1,
        "review_oldest_days": 4.2,
        "blockers_total": 5,
        "blockers": ["b0", "b1"],
        "waiting": 4,
        "waiting_escalated": 1,
        "waiting_oldest_hours": 30,
    }
    text = svc.render_sprint_report(rows)
    assert text.splitlines() == [
        "📅 Weekly report 12 Dec–18 Dec — Checkout Sprint (day 11 of 12)",
        "✅ Done: 5 this week (↑ vs 3 last week)",
        "🤖 Agent-merged: 2 of 5 finished (40.0%)",
        "👀 In review 2+d: 1 (oldest 4.2d)",
        "🚧 Blockers: 5 — b0 · b1",
        "⏳ Waiting on you: 4 (1 escalated, oldest 30h)",
    ]
    flat = {
        **rows,
        "done_this_week": 3,
        "finished_tasks": 0,
        "agent_done_tasks": 0,
        "agent_share": None,
        "review_stuck": 0,
        "blockers": [],
        "blockers_total": 0,
        "waiting": 0,
    }
    assert "Done: 3 this week (→ vs 3 last week)" in svc.render_sprint_report(flat)
    assert "Agent-merged: 0 of 0 finished\n" in svc.render_sprint_report(flat)
    assert "In review 2+d: 0\n" in svc.render_sprint_report(flat)
    assert "Blockers: 0\n" in svc.render_sprint_report(flat)
    assert "Waiting on you: 0" in svc.render_sprint_report(flat)
    assert "Done: 2 this week (↓ vs 3 last week)" in svc.render_sprint_report(
        {**rows, "done_this_week": 2}
    )


def test_one_moved_number_still_sends():
    quiet = {
        "done_this_week": 0,
        "review_stuck": 0,
        "blockers_total": 0,
        "waiting": 0,
        "done_last_week": 5,  # not an input: a drop from last week is still silence
        "sprint": {"ended_days_ago": 2},  # nor is the sprint line: a sprint that ended
    }
    assert svc.quiet_week(quiet)
    for key in ("done_this_week", "review_stuck", "blockers_total", "waiting"):
        assert not svc.quiet_week({**quiet, key: 1}), key


def test_the_task_pushes_one_text_on_every_transport(monkeypatch):
    sent = []

    async def _push(text, telegram_text):
        sent.append((text, telegram_text))
        return {"pushed": 1, "skipped": None}

    db = _Sess(_sprint(), SimpleNamespace(this_week=5, last_week=3), (5, 2), _stuck(4))
    _wire(monkeypatch)
    _wire_task(monkeypatch, db)
    monkeypatch.setattr(brief_tasks, "push_text", _push)
    out = brief_tasks.generate_sprint_report()  # inline: no broker on this box
    assert len(sent) == 1 and sent[0][0] == sent[0][1] == out["report"]
    assert "✅ Done: 5 this week (↑ vs 3 last week)" in out["report"]
    assert out["pushed"] == 1


def test_an_empty_week_pushes_nothing_and_the_log_says_why(monkeypatch, caplog):
    sent = []

    async def _push(text, telegram_text):
        sent.append(text)
        return {"pushed": 1, "skipped": None}

    db = _Sess(_sprint(), SimpleNamespace(this_week=0, last_week=0), (0, 0), [])
    _wire(monkeypatch, blockers=0, queue=())
    _wire_task(monkeypatch, db)
    monkeypatch.setattr(brief_tasks, "push_text", _push)
    with caplog.at_level(logging.INFO, logger="app.tasks.brief_tasks"):
        out = brief_tasks.generate_sprint_report()
    assert sent == []
    assert out == {"skipped": "quiet", "report": out["report"]}
    assert "Done: 0 this week" in out["report"] and "Waiting on you: 0" in out["report"]
    assert [r.getMessage() for r in caplog.records if "withheld" in r.getMessage()] == [
        "Weekly sprint report withheld: nothing done, stuck or waiting this week"
    ]


def test_the_beat_entry_is_off_until_a_crontab_is_set():
    assert settings.sprint_report_cron == ""
    assert "sprint-report" not in celery_app.conf.beat_schedule
