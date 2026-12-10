"""Pure tests for the approved standup digest (issue #97).

No network, no DB: the chat clients in ``brief_tasks`` are the recorders from
test_brief_push and the transport settings are pinned through monkeypatch.
"""

from datetime import date, datetime, timezone

import test_brief_push
from app.models.proposal import Proposal
from app.services.proposal_executor import execute
from app.services.standup_service import StandupService
from test_brief_push import configure

# Bound, not imported: pytest finds fixtures by module attribute, and this keeps
# ruff's F811 (unused import redefined by each test's ``pushes`` parameter) quiet.
pushes = test_brief_push.pushes

ON = date(2026, 12, 10)
RAW = "RAW-ANSWER-ONLY-EVER-SENT-BY-DM"
SUMMARY = {
    "blockers": [
        {
            "member": "Sarah Chen",
            "issue": "Loyalty DAL (#4109)",
            "severity": "High",
            "suggestedAction": "Pair with Jonah Klein on the migration",
        },
        {"member": "Priya Nair", "issue": "Checkout timeout", "severity": "Low"},
    ],
    "risks": [],
    "recommendations": ["Move the iOS invite flow out of sprint 2403"],
    "summary": "Storefront is on track; one blocker needs an owner today.",
    "members": [{"member": "Sarah Chen", "yesterday": RAW, "today": RAW}],
}


def standup_proposal(content=SUMMARY):
    return Proposal(
        type="standup", state="approved", content=content, created_at=datetime.now(timezone.utc)
    )


def test_renderers_emit_sections_not_raw_answers():
    tg = StandupService.to_telegram_text(SUMMARY, ON)
    webex = StandupService.to_webex_markdown(SUMMARY, ON)
    assert tg.splitlines()[0] == "🧑‍🤝‍🧑 Standup digest — 2026-12-10"
    assert "Sarah Chen: Loyalty DAL (#4109) (High) → Pair with Jonah Klein on the migration" in tg
    assert "• Priya Nair: Checkout timeout (Low)\n" in tg  # no suggested action → no arrow
    assert "Summary: Storefront is on track" in tg
    assert "Blockers:" in tg and "Recommendations:" in tg and "Risks:" not in tg
    assert "**" not in tg
    assert "**Blockers:**" in webex and "**Standup digest — 2026-12-10**" in webex
    assert "- Sarah Chen" in webex and "•" not in webex
    assert RAW not in tg and RAW not in webex


async def test_approve_posts_digest_and_executes(monkeypatch, pushes):
    configure(monkeypatch, webex_token="x", webex_targets="room@x")
    p = standup_proposal()
    await execute(p, "mahmoud", None)
    assert p.state == "executed"
    assert p.execution_result["action"] == "post_digest"
    assert p.execution_result["pushed"] == 1
    assert "Standup digest — " in pushes.sent["webex"][0][1] and pushes.sent["webex"][0][0] == "room@x"


async def test_approve_without_a_channel_stays_approved(pushes):
    p = standup_proposal()
    await execute(p, "mahmoud", None)
    assert p.state == "approved"
    assert "not posted" in p.execution_result["note"]
    assert pushes.built == []


async def test_failed_push_stays_approved_without_the_no_channel_note(monkeypatch, pushes):
    configure(monkeypatch, telegram_token="tg", telegram_chats="1")
    pushes.failing.add("telegram")
    p = standup_proposal()
    await execute(p, "mahmoud", None)
    assert p.state == "approved" and "note" not in p.execution_result
    assert p.execution_result["pushed"] == 0 and p.execution_result["failed"]


async def test_empty_content_does_not_raise(monkeypatch, pushes):
    configure(monkeypatch, telegram_token="tg", telegram_chats="1")
    p = standup_proposal(content=None)
    await execute(p, "mahmoud", None)
    assert p.execution_result["action"] == "post_digest"
    assert "error" not in p.execution_result
    assert pushes.sent["telegram"][0][1].startswith("🧑‍🤝‍🧑 Standup digest")
