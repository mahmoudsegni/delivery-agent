"""MCP endpoint contract (#16): the mounted Streamable HTTP app answers a
real JSON-RPC handshake and exposes the eleven read-only tools.

No DB, no network (test_forecast philosophy): we drive the full FastAPI app
in-process — through the /mcp mount and its lifespan — and only exercise
initialize/tools/list. The tools themselves are thin glue over services
tested elsewhere.
"""

import asyncio
import json

import httpx

from app.config import settings
from app.main import app

INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}


def parse_sse(text: str) -> dict:
    """The server may answer application/json or text/event-stream."""
    if text.lstrip().startswith("{"):
        return json.loads(text)
    return json.loads(next(ln.removeprefix("data: ") for ln in text.splitlines() if ln.startswith("data: ")))


async def _drive() -> list[str]:
    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            headers = {"Accept": "application/json, text/event-stream"}
            r = await c.post("/mcp", json=INIT, headers=headers)
            assert r.status_code == 200, r.text
            server_info = parse_sse(r.text)["result"]["serverInfo"]
            assert server_info["name"] == "delivery-agent"
            sid = r.headers.get("mcp-session-id")
            if sid:
                headers["mcp-session-id"] = sid
            await c.post(
                "/mcp",
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                headers=headers,
            )
            r = await c.post(
                "/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers=headers
            )
            assert r.status_code == 200, r.text
            names = [t["name"] for t in parse_sse(r.text)["result"]["tools"]]
            # Same initialize through the passcode gate, unlocked by MCP_TOKEN
            # (issue #113). Fresh headers: a second initialize must not carry
            # the first session's id.
            settings.passcode, settings.mcp_token = "sesame", "t0k"
            try:
                r = await c.post(
                    "/mcp",
                    json=INIT,
                    headers={"Accept": headers["Accept"], "Authorization": "Bearer t0k"},
                )
                assert r.status_code == 200 and "serverInfo" in r.text, r.text
            finally:
                settings.passcode, settings.mcp_token = "", ""
            return names


def test_mcp_mount_handshake_and_tool_registry():
    names = asyncio.run(_drive())
    assert set(names) == {
        "delivery_snapshot",
        "backlog",
        "forecast",
        "sprints",
        "grooming",
        "flow",
        "review_aging",
        "decisions",
        "blockers",
        "capacity",
        "sprint_report",
    }


def test_blockers_and_capacity_tools(monkeypatch):
    """The two /blockers + /team mirrors (#117): fake session + services, no DB."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import UUID

    import app.mcp_server as m
    from app.schemas.dashboard import TeamLoadRow

    monkeypatch.setattr(m, "async_session_maker", lambda: AsyncMock())  # async ctx mgr
    monkeypatch.setattr(
        m.AgentAnalysisService,
        "detect_blockers_data",
        AsyncMock(
            return_value={
                "summary": {"totalBlockers": 25},
                "blockers": [{"type": f"b{i}"} for i in range(25)],
            }
        ),
    )
    out = json.loads(asyncio.run(m.blockers()))
    assert len(out["blockers"]) == 20 and out["summary"]["totalBlockers"] == 25

    sprint = SimpleNamespace(id=UUID("00000000-0000-0000-0000-000000000001"), name="Sprint 2401")
    row = TeamLoadRow(
        id="m1", name="Sarah Chen", capacity_hours=30, assigned_hours=40,
        open_points=5, in_progress=2, done=1, stale=0,
    )
    monkeypatch.setattr(m.SprintService, "get_active_sprint", AsyncMock(return_value=None))
    assert json.loads(asyncio.run(m.capacity())) == {"sprint": None, "members": []}
    monkeypatch.setattr(m.SprintService, "get_active_sprint", AsyncMock(return_value=sprint))
    monkeypatch.setattr(m.DashboardService, "team_load", AsyncMock(return_value=[row]))
    assert json.loads(asyncio.run(m.capacity())) == {
        "sprint": {"id": "00000000-0000-0000-0000-000000000001", "name": "Sprint 2401"},
        "members": [row.model_dump(mode="json")],
    }


def test_sprint_report_tool_carries_the_text_and_the_numbers(monkeypatch):
    """The /report twin (#195): the Friday text under "text", the rows beside it."""
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock

    import app.mcp_server as m
    from app.services.sprint_report_service import render_sprint_report

    rows = {
        "until": datetime(2026, 12, 18, 9, tzinfo=timezone.utc),
        "sprint": None,
        "done_this_week": 5,
        "done_last_week": 3,
        "finished_tasks": 0,
        "agent_done_tasks": 0,
        "agent_share": None,
        "review_threshold_days": settings.review_aging_days,
        "review_stuck": 0,
        "review_oldest_days": None,
        "blockers_total": 0,
        "blockers": [],
        "waiting": 0,
        "waiting_escalated": 0,
        "waiting_oldest_hours": None,
    }
    seen = []

    async def _rows(db):
        seen.append(db)
        return rows

    maker = AsyncMock()
    monkeypatch.setattr(m, "async_session_maker", lambda: maker)
    monkeypatch.setattr(m, "sprint_report_rows", _rows)
    out = json.loads(asyncio.run(m.sprint_report()))
    assert out.pop("text") == render_sprint_report(rows)
    assert out == {**rows, "until": "2026-12-18 09:00:00+00:00"}
    assert seen == [maker.__aenter__.return_value]  # the session the maker entered


def test_decision_row_carries_age_not_reasoning():
    """The MCP queue row is what + how old; reasoning and confidence stay out."""
    from datetime import datetime, timedelta, timezone

    from app.api.v1.exec import DecisionItem
    from app.mcp_server import _decision_row

    now = datetime(2026, 12, 7, tzinfo=timezone.utc)
    base = dict(
        id="p1", type="retro_digest", state="pending_review", scope="sprint",
        escalated=True, summary="Retro digest", reasoning="long LLM text",
    )
    assert _decision_row(DecisionItem(**base, created_at=now - timedelta(hours=30)), now) == {
        "id": "p1", "type": "retro_digest", "state": "pending_review", "escalated": True,
        "summary": "Retro digest", "age_hours": 30, "task_id": None, "task_title": None,
        "pr_url": None, "run_status": None,
    }
    assert _decision_row(DecisionItem(**base), now)["age_hours"] is None
