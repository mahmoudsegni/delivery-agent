"""Pure tests for the markdown brief export (issue #15).

Same philosophy as test_demo_mode / test_passcode_gate: no network, no DB.
``to_markdown`` runs on an in-memory Brief; the endpoint is exercised through
TestClient with ``get_db`` overridden by a stub session — the same query the
route issues, answered without Postgres.
"""

from datetime import date

from fastapi.testclient import TestClient

from app.database import get_db
from app.main import app
from app.models.brief import Brief
from app.services.brief_service import BriefService

def make_brief() -> Brief:
    return Brief(
        brief_date=date(2026, 11, 15),
        headline="Sprint 2404 on track",
        content={
            "shipped": ["Payment retry job"],
            "ai_delivered": ["Refactored checkout tests"],
            "risks": [],
            "needs_decision": ["Approve the Storefront rollout"],
            "numbers": {"confidence": "82%"},
            "narrative": "Steady day.",
        },
    )


def test_to_markdown_shape():
    md = BriefService.to_markdown(make_brief())
    assert md.startswith("# ")
    assert "2026-11-15" in md
    assert "## Shipped" in md and "- Payment retry job" in md
    assert "## Needs your decision" in md
    assert "## Numbers" in md and "- confidence: 82%" in md
    assert "Risks" not in md  # empty sections are skipped


def test_to_telegram_text_is_plain():
    tg = BriefService.to_telegram_text(make_brief())
    assert tg.startswith("☀️ Morning brief — 2026-11-15")
    assert "**" not in tg
    assert "Shipped:" in tg and "• Payment retry job" in tg
    assert "- Payment retry job" not in tg


def test_to_markdown_survives_empty_content():
    brief = Brief(brief_date=date(2026, 11, 15), headline="", content={})
    md = BriefService.to_markdown(brief)
    assert md == f"# Morning brief — {date(2026, 11, 15)}"


def test_decided_section_renders_only_when_present():
    line = "approved by mahmoud: Scope creep in Sprint 2403"
    brief = make_brief()
    brief.content["decided"] = [line]
    md = BriefService.to_markdown(brief)
    assert "## Needs your decision" in md and "## Decided" in md and f"- {line}" in md
    assert md.index("## Needs your decision") < md.index("## Decided")  # after it, as specified
    tg = BriefService.to_telegram_text(brief)
    assert "Decided:" in tg and f"• {line}" in tg
    wx = BriefService.to_webex_markdown(brief)
    assert "**Decided**" in wx and f"- {line}" in wx
    # Briefs written before the key existed: no heading in any renderer.
    for out in (BriefService.to_markdown(make_brief()), BriefService.to_telegram_text(make_brief()),
                BriefService.to_webex_markdown(make_brief())):
        assert "Decided" not in out


def test_to_slack_text_rewrites_links_and_bold():
    assert BriefService.to_slack_text("**Title** · [Dashboard](http://x)") == "*Title* · <http://x|Dashboard>"


class _FakeResult:
    def __init__(self, obj):
        self._obj = obj

    def scalar_one_or_none(self):
        return self._obj


class _FakeDB:
    def __init__(self, brief):
        self._brief = brief

    async def execute(self, *_args, **_kw):
        return _FakeResult(self._brief)


def _client(brief) -> TestClient:
    # Override must stay registered for the client's lifetime — popped by the
    # caller's finally, mirroring the settings toggles in test_passcode_gate.
    app.dependency_overrides[get_db] = lambda: _FakeDB(brief)
    return TestClient(app)


def test_endpoint_returns_markdown():
    brief = make_brief()
    try:
        res = _client(brief).get("/api/v1/briefs/0b9d5f6e-1111-4222-8333-444455556666/markdown")
    finally:
        app.dependency_overrides.pop(get_db, None)
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("text/markdown")
    assert res.text.startswith("# ")


def test_endpoint_404_for_unknown_id():
    try:
        res = _client(None).get("/api/v1/briefs/00000000-0000-0000-0000-000000000000/markdown")
    finally:
        app.dependency_overrides.pop(get_db, None)
    assert res.status_code == 404
