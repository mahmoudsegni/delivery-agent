"""MCP endpoint contract (#16): the mounted Streamable HTTP app answers a
real JSON-RPC handshake and exposes the eight read-only tools.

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
    }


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
