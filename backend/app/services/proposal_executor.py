"""What happens in the real world when a human approves a proposal.

Azure DevOps is read-only for this deployment (PUSH_ENABLED=false), so
"executing" never writes to ADO. What it does:

- blocker_detection: DMs each blocked item's owner on Webex with the item,
  the suggested action and a link — the escalation actually reaches a person.
- sprint_planning: produces the ready-to-apply checklist (one ADO link per
  item) so applying the plan in ADO is a click-through, not a re-typing job.
- retro_digest: saves the approved markdown to Sprint.retrospective_notes
  (the caller's commit makes it durable — nothing is committed here).
- scope_cut: produces the move-out checklist for the items proposed to defer
  (same read-only rule as sprint_planning — nothing moves in ADO from here).

``apply_decision`` is the one pending_review -> approved/rejected transition;
the REST routes and the Telegram ``/approve`` / ``/reject`` commands both go
through it so ``decisions.csv`` and the Command Center always know who decided.

Every outcome (sent / skipped / failed, per person) lands in
``execution_result`` so the audit trail shows exactly what happened.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.integrations.webex_client import (
    WebexClient,
    WebexError,
    WebexRecipientError,
    can_deliver,
)
from app.models.proposal import Proposal
from app.models.sprint import Sprint

logger = logging.getLogger(__name__)


def _report(proposal: Proposal) -> dict[str, Any]:
    content = proposal.content or {}
    report = content.get("report")
    return report if isinstance(report, dict) else {}


async def _notify_blocker_owners(proposal: Proposal, approver: str) -> dict[str, Any]:
    blockers = [b for b in _report(proposal).get("blockers", []) if isinstance(b, dict)]
    if not settings.webex_bot_token:
        return {"action": "notify_owners", "sent": [], "skipped": [],
                "note": "Webex is not configured (WEBEX_BOT_TOKEN) — nobody was notified."}

    # One message per person, listing all of their items.
    by_email: dict[str, list[dict[str, Any]]] = {}
    skipped: list[str] = []
    for b in blockers:
        email = b.get("email")
        if not can_deliver(email):
            skipped.append(f"{b.get('member', 'Unassigned')}: no Webex email on record")
            continue
        by_email.setdefault(email, []).append(b)

    client = WebexClient(settings.webex_bot_token, base_url=settings.webex_api_base)
    sent: list[str] = []
    failed: list[str] = []
    for email, items in by_email.items():
        lines = [f"Hi {items[0].get('member', '')} — {approver} flagged these as blocked. "
                 "What do you need to move them?"]
        for b in items:
            link = f"[{b.get('item')}]({b['url']})" if b.get("url") else b.get("item")
            lines.append(f"- **{link}** {b.get('title', '')} — {b.get('description', '')}")
            if b.get("suggestedAction"):
                lines.append(f"  - Suggested: {b['suggestedAction']}")
        try:
            await client.send_to_email(email, "\n".join(lines))
            sent.append(email)
        except WebexRecipientError:
            skipped.append(f"{email}: not reachable on Webex")
        except (WebexError, Exception) as exc:  # noqa: BLE001 - report, don't crash the approval
            logger.warning("Blocker notification to %s failed: %s", email, exc)
            failed.append(f"{email}: {exc}")
    result = {"action": "notify_owners", "sent": sent, "skipped": skipped, "failed": failed}
    if settings.webex_redirect_to:
        result["note"] = f"Test mode: every message went to {settings.webex_redirect_to}, not to the owners."
    return result


def _sprint_checklist(proposal: Proposal) -> dict[str, Any]:
    report = _report(proposal)
    items = [
        {"item": p.get("id"), "title": p.get("title"), "url": p.get("url")}
        for p in report.get("proposedItems", []) if isinstance(p, dict)
    ]
    return {
        "action": "apply_in_ado",
        "targetSprint": report.get("targetSprint"),
        "items": items,
        "note": "Azure DevOps is read-only from here: move these items into the sprint in ADO "
                "(links included). The next sync will pick the change up.",
    }


def _scope_cut_checklist(proposal: Proposal) -> dict[str, Any]:
    content = proposal.content or {}
    titles = {i["item"]: i.get("title") for i in content.get("items", []) if isinstance(i, dict)}
    return {
        "action": "apply_in_ado",
        "targetSprint": content.get("sprint_id"),
        "items": [{"item": d, "title": titles.get(d, "")} for d in content.get("defer", [])],
        "note": "Azure DevOps is read-only from here: move these items out of the sprint in ADO "
                "(next sprint or backlog). The next sync will pick the change up.",
    }


async def _save_retro(proposal: Proposal, db: AsyncSession | None) -> dict[str, Any]:
    content = proposal.content or {}
    sprint_id = UUID(content.get("sprint_id"))
    markdown = content.get("markdown") or ""
    if db is None:
        return {"action": "save_retro", "saved": False, "note": "no session"}
    sprint = (await db.execute(select(Sprint).where(Sprint.id == sprint_id))).scalar_one_or_none()
    if sprint is None:
        return {"action": "save_retro", "saved": False, "note": "sprint not found"}
    sprint.retrospective_notes = markdown
    return {"action": "save_retro", "saved": True, "sprint_id": str(sprint_id), "chars": len(markdown)}


async def apply_decision(
    db: AsyncSession, proposal_id: UUID, *, approve: bool, reason: str | None, reviewer: str
) -> Proposal:
    """Approve or reject a pending proposal, attributed to ``reviewer``.

    Raises LookupError (unknown id) or ValueError(current state); each caller
    maps those to its own 404 / 400. Publishing the live-update event stays
    with the caller.
    """
    proposal = (
        await db.execute(select(Proposal).where(Proposal.id == proposal_id))
    ).scalar_one_or_none()
    if proposal is None:
        raise LookupError(str(proposal_id))
    if proposal.state != "pending_review":
        raise ValueError(proposal.state)

    proposal.reviewed_at = datetime.now(timezone.utc)
    proposal.reviewed_by = reviewer
    if approve:
        proposal.state = "approved"
        if reason:
            proposal.execution_result = {
                **(proposal.execution_result or {}), "approval_reason": reason,
            }
        # Approval does something: notify blocker owners / produce the ADO checklist / save the retro.
        await execute(proposal, reviewer, db)
    else:
        proposal.state = "rejected"
        proposal.execution_result = {
            **(proposal.execution_result or {}),
            "rejection_reason": reason or "No reason provided",
        }
    await db.commit()
    await db.refresh(proposal)
    return proposal


async def execute(proposal: Proposal, approver: str, db: AsyncSession | None = None) -> None:
    """Run the side effect for an approved proposal. Never raises."""
    try:
        if proposal.type == "blocker_detection":
            result = await _notify_blocker_owners(proposal, approver)
            if result.get("sent"):
                proposal.state = "executed"
        elif proposal.type == "retro_digest":
            result = await _save_retro(proposal, db)
            if result.get("saved"):
                proposal.state = "executed"
        elif proposal.type == "sprint_planning":
            result = _sprint_checklist(proposal)
        elif proposal.type == "scope_cut":
            result = _scope_cut_checklist(proposal)
        else:
            return
    except Exception as exc:  # noqa: BLE001
        logger.exception("Executing proposal %s failed", proposal.id)
        result = {"error": str(exc)}
    result["executed_at"] = datetime.now(timezone.utc).isoformat()
    proposal.execution_result = {**(proposal.execution_result or {}), **result}
