"""What happens in the real world when a human approves a proposal.

Azure DevOps is read-only for this deployment (PUSH_ENABLED=false), so
"executing" never writes to ADO. What it does:

- blocker_detection: DMs each blocked item's owner over Telegram when linked,
  else Webex, with the item, the suggested action and a link — the escalation
  actually reaches a person.
- sprint_planning: moves each planned item into the sprint on GitHub / Jira /
  Linear (milestone, fix version, cycle) when PUSH_ENABLED is on; whatever did
  not move — and everything, on ADO / the demo / with push off — stays on the
  ready-to-apply checklist so applying the plan is a click-through, not a
  re-typing job.
- retro_digest: saves the approved markdown to Sprint.retrospective_notes
  (the caller's commit makes it durable — nothing is committed here).
- release_notes: saves the approved markdown to Sprint.release_notes — the same
  helper and the same caller-commits rule as retro_digest.
- acceptance_drafts: writes the approved description + acceptance criteria to
  each drafted item (local row, then GitHub / Jira / Linear when PUSH_ENABLED is
  on); an item described since the draft is skipped.
- scope_cut: takes the deferred items out of the sprint on GitHub / Jira /
  Linear the same way; the move-out checklist keeps the rest.
- standup: posts the approved digest to the team's brief rooms over every
  configured transport (``brief_tasks.push_text``) — "digests land in the team
  channel" is this branch.

``apply_decision`` is the one pending_review -> approved/rejected transition;
the REST routes and the Telegram ``/approve`` / ``/reject`` commands both go
through it so ``decisions.csv`` and the Command Center always know who decided.

Every outcome (sent / skipped / failed, per person) lands in
``execution_result`` so the audit trail shows exactly what happened.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.integrations.factory import get_task_provider
from app.integrations.task_provider import ExternalTaskUpdate
from app.integrations.telegram_client import TelegramClient
from app.integrations.webex_client import (
    WebexClient,
    WebexError,
    WebexRecipientError,
    can_deliver,
)
from app.models.proposal import Proposal
from app.models.sprint import Sprint
from app.models.task import Task
from app.models.team import TeamMember
from app.services.standup_service import StandupService
from app.services.task_service import rearm_autopilot
from app.tasks.brief_tasks import push_text

logger = logging.getLogger(__name__)


def _report(proposal: Proposal) -> dict[str, Any]:
    content = proposal.content or {}
    report = content.get("report")
    return report if isinstance(report, dict) else {}


async def _notify_blocker_owners(
    proposal: Proposal, approver: str, db: AsyncSession | None
) -> dict[str, Any]:
    blockers = [b for b in _report(proposal).get("blockers", []) if isinstance(b, dict)]
    if not settings.telegram_bot_token and not settings.webex_bot_token:
        return {"action": "notify_owners", "sent": [], "skipped": [],
                "note": "No chat transport configured (TELEGRAM_BOT_TOKEN / WEBEX_BOT_TOKEN) "
                        "— nobody was notified."}

    # Telegram wins when the owner linked a chat id — same rule as notify.notify_members.
    # ponytail: third copy of that routing rule (notify_members, standup_tasks) — consolidate
    # into notify.notify_member when a fourth caller appears, not before.
    chats: dict[str, str] = {}
    if settings.telegram_bot_token and db is not None:
        emails = [b["email"] for b in blockers if b.get("email")]
        if emails:
            linked = (
                await db.execute(select(TeamMember).where(TeamMember.email.in_(emails)))
            ).scalars()
            chats = {m.email: m.telegram_chat_id for m in linked if m.telegram_chat_id}
    telegram = TelegramClient(settings.telegram_bot_token) if settings.telegram_bot_token else None
    webex = (
        WebexClient(settings.webex_bot_token, base_url=settings.webex_api_base)
        if settings.webex_bot_token
        else None
    )

    # One message per person, listing all of their items.
    by_email: dict[str, list[dict[str, Any]]] = {}
    for b in blockers:
        # No email at all still groups (test mode routes everyone to the tester).
        by_email.setdefault(b.get("email") or "", []).append(b)

    sent: list[str] = []
    skipped: list[str] = []
    failed: list[str] = []
    for email, items in by_email.items():
        lines = [f"Hi {items[0].get('member', '')} — {approver} flagged these as blocked. "
                 "What do you need to move them?"]
        for b in items:
            link = f"[{b.get('item')}]({b['url']})" if b.get("url") else b.get("item")
            lines.append(f"- **{link}** {b.get('title', '')} — {b.get('description', '')}")
            if b.get("suggestedAction"):
                lines.append(f"  - Suggested: {b['suggestedAction']}")
        text = "\n".join(lines)
        chat_id = chats.get(email)
        if telegram and chat_id:
            # TelegramClient sends no parse_mode: Webex markdown would render raw.
            plain = re.sub(r"\[([^\]]+)\]\((\S+)\)", r"\1: \2", text).replace("**", "")
            try:
                await telegram.send_message(chat_id, plain)
                sent.append(email)
            except Exception as exc:  # noqa: BLE001 - fail-soft, the other owners still get theirs
                logger.warning("Blocker notification to %s failed: %s", email, exc)
                failed.append(f"{email}: {exc}")
            continue
        if webex is None or not can_deliver(email):
            skipped.append(f"{items[0].get('member', 'Unassigned')}: no Telegram link "
                           "and no Webex email on record")
            continue
        try:
            await webex.send_to_email(email, text)
            sent.append(email)
        except WebexRecipientError:
            skipped.append(f"{email}: not reachable on Webex")
        except (WebexError, Exception) as exc:  # noqa: BLE001 - report, don't crash the approval
            logger.warning("Blocker notification to %s failed: %s", email, exc)
            failed.append(f"{email}: {exc}")
    result = {"action": "notify_owners", "sent": sent, "skipped": skipped, "failed": failed}
    if settings.webex_redirect_to:
        result["note"] = (f"Test mode: every Webex message went to {settings.webex_redirect_to}, "
                          "not to the owners.")
    return result


# Providers whose items take a sprint move or a drafted description from here.
# Azure DevOps stays read-only (the checklist), so does every demo provider.
_TRACKER_PROVIDERS = frozenset({"github", "jira", "linear", "gitlab"})


async def _move_on_tracker(
    refs: list[str], sprint_name: str | None, db: AsyncSession | None
) -> dict[str, str] | None:
    """Move ``#ref`` items into (``sprint_name``) or out of (``None``) the tracker's sprint.

    ``{ref: "moved" | "not on the tracker" | "error: ..."}`` per ref, or None when
    nothing can move from here: no tracker provider, PUSH_ENABLED off, or no
    session to resolve the refs on (a bare ``execute()`` from a test).
    """
    if settings.integration_provider not in _TRACKER_PROVIDERS or not settings.push_enabled or db is None:
        return None
    provider = get_task_provider()
    outcome: dict[str, str] = {}
    for ref in refs:
        external_id = ref.lstrip("#")
        found = (
            await db.execute(select(Task.id).where(Task.external_id == external_id))
        ).scalars().first()
        if found is None:
            outcome[ref] = "not on the tracker"
            continue
        changes = (
            ExternalTaskUpdate(sprint_name=sprint_name) if sprint_name else ExternalTaskUpdate(clear_sprint=True)
        )
        try:
            await provider.update_task(external_id, changes)
            outcome[ref] = "moved"
        except Exception as exc:  # noqa: BLE001 - one bad item must not stop the rest
            logger.warning("Moving %s to sprint %r on the tracker failed: %s", ref, sprint_name, exc)
            outcome[ref] = f"error: {exc}"
    return outcome


def _checklist_note(direction: str, sprint: str | None) -> str:
    """The note on a checklist that survived the tracker attempt (``_with_tracker_moves``)."""
    if settings.integration_provider not in _TRACKER_PROVIDERS:
        return (
            f"Azure DevOps is read-only from here: move these items {direction} the sprint in ADO "
            "(links included). The next sync will pick the change up."
        )
    target = f"{sprint!r} " if sprint else "the sprint "
    why = "Tracker push is off (PUSH_ENABLED=false): " if not settings.push_enabled else ""
    return (
        f"{why}Move these items {direction} {target}on {settings.integration_provider} by hand. "
        "The next sync will pick the change up."
    )


async def _with_tracker_moves(
    checklist: dict[str, Any],
    sprint_name: str | None,
    db: AsyncSession | None,
    direction: str,
    clear: bool = False,
) -> dict[str, Any]:
    """Try the tracker first; the checklist keeps whatever did not move.

    ``clear`` is the scope cut's direction: out of the sprint, so the tracker
    field is removed rather than set. No sprint name, no move — a plan without
    a target must not clear anything.
    """
    items = checklist["items"]
    refs = [i["item"] for i in items]
    outcome = (
        await _move_on_tracker(refs, None if clear else sprint_name, db) if refs and sprint_name else None
    )
    if outcome is None:
        return {**checklist, "note": _checklist_note(direction, sprint_name)}
    moved = [r for r, s in outcome.items() if s == "moved"]
    failed = [f"{r}: {s}" for r, s in outcome.items() if s.startswith("error")]
    skipped = [f"{r}: {s}" for r, s in outcome.items() if s == "not on the tracker"]
    remaining = [i for i in items if i["item"] not in moved]
    return {
        "action": "apply_in_tracker",
        "targetSprint": sprint_name,
        "items": remaining,
        "moved": moved,
        "skipped": skipped,
        "failed": failed,
        "note": (
            f"Moved {len(moved)} item(s) {direction} {sprint_name!r} on the tracker "
            f"({settings.integration_provider}); the next sync picks the change up."
            + (" The items listed did not move — they need a human." if remaining else "")
        ),
    }


def _applied(result: dict[str, Any]) -> bool:
    """Every tracker item moved — nothing is left for a human to do by hand.

    A failed item stays on ``items``, so the empty checklist covers it.
    """
    return bool(result.get("moved")) and not result["items"]


async def _sprint_checklist(proposal: Proposal, db: AsyncSession | None) -> dict[str, Any]:
    report = _report(proposal)
    sprint_name = report.get("targetSprint")
    checklist = {
        "action": "apply_in_ado",
        "targetSprint": sprint_name,
        "items": [
            {"item": p.get("id"), "title": p.get("title"), "url": p.get("url")}
            for p in report.get("proposedItems", []) if isinstance(p, dict)
        ],
    }
    return await _with_tracker_moves(checklist, sprint_name, db, "into")


async def _scope_cut_checklist(proposal: Proposal, db: AsyncSession | None) -> dict[str, Any]:
    content = proposal.content or {}
    titles = {i["item"]: i.get("title") for i in content.get("items", []) if isinstance(i, dict)}
    sprint_name: str | None = None
    if db is not None and content.get("sprint_id"):
        sprint = (
            await db.execute(select(Sprint).where(Sprint.id == UUID(content["sprint_id"])))
        ).scalar_one_or_none()
        sprint_name = sprint.name if sprint else None
    checklist = {
        "action": "apply_in_ado",
        "targetSprint": content.get("sprint_id"),
        "items": [{"item": d, "title": titles.get(d, "")} for d in content.get("defer", [])],
    }
    return await _with_tracker_moves(checklist, sprint_name, db, "out of", clear=True)


async def _save_to_sprint(
    proposal: Proposal, db: AsyncSession | None, field: str, action: str
) -> dict[str, Any]:
    """Write an approved draft's markdown to one sprint column (retro, release notes)."""
    content = proposal.content or {}
    sprint_id = UUID(content.get("sprint_id"))
    markdown = content.get("markdown") or ""
    if db is None:
        return {"action": action, "saved": False, "note": "no session"}
    sprint = (await db.execute(select(Sprint).where(Sprint.id == sprint_id))).scalar_one_or_none()
    if sprint is None:
        return {"action": action, "saved": False, "note": "sprint not found"}
    setattr(sprint, field, markdown)
    return {"action": action, "saved": True, "sprint_id": str(sprint_id), "chars": len(markdown)}


async def _post_digest(proposal: Proposal) -> dict[str, Any]:
    content = proposal.content or {}
    day = proposal.created_at.date()  # the analysis moment: the summary carries no date
    result = {
        "action": "post_digest",
        **await push_text(
            StandupService.to_webex_markdown(content, day),
            StandupService.to_telegram_text(content, day),
        ),
    }
    if result.get("skipped"):  # only the no-target case; a failed send lists itself in "failed"
        result["note"] = (
            "No brief channel configured (TELEGRAM_BRIEF_CHAT_ID / WEBEX_BRIEF_TARGETS / "
            "SLACK_BRIEF_CHANNEL) — digest approved, not posted."
        )
    return result


async def _write_acceptance_drafts(
    proposal: Proposal, db: AsyncSession | None
) -> dict[str, Any]:
    """Write an approved backlog draft's description + criteria to its items.

    The local rows first; then, on GitHub / Jira / Linear with PUSH_ENABLED on,
    the tracker's items too (the body carries the criteria section the way
    ``create_task`` writes it). An item described since the draft is skipped,
    never overwritten; one bad item does not stop the rest.
    """
    result: dict[str, Any] = {
        "action": "write_acceptance_drafts", "written": [], "skipped": [], "failed": [],
    }
    drafts = [i for i in _report(proposal).get("items", []) if isinstance(i, dict)]
    if db is None or not drafts:
        return result
    tasks = (
        await db.execute(select(Task).where(Task.id.in_([i["task_id"] for i in drafts])))
    ).scalars().all()
    by_id = {t.id: t for t in tasks}
    push = settings.integration_provider in _TRACKER_PROVIDERS and settings.push_enabled
    provider = get_task_provider() if push else None
    for d in drafts:
        t = by_id.get(d.get("task_id") or "")
        if t is None:
            result["skipped"].append(f"{d.get('item')}: not found")
            continue
        if (t.description or "").strip():
            result["skipped"].append(f"{d['item']}: already has a description")
            continue
        t.description = d["description"]
        t.acceptance_criteria = "\n".join(f"- {c}" for c in d.get("acceptance_criteria") or []) or None
        rearm_autopilot(t, ("description",))
        result["written"].append(d["item"])
        if provider is None or not t.external_id:
            continue
        try:
            await provider.update_task(
                t.external_id,
                ExternalTaskUpdate(description=t.description, acceptance_criteria=t.acceptance_criteria),
            )
            result.setdefault("pushed", []).append(d["item"])
        except Exception as exc:  # noqa: BLE001 - the local write stands; name the tracker row
            logger.warning("Writing the draft for %s to the tracker failed: %s", d["item"], exc)
            result["failed"].append(f"{d['item']}: {exc}")
    if provider is None:
        why = (
            "Azure DevOps is read-only from here" if settings.integration_provider == "tfs"
            else "PUSH_ENABLED is off" if settings.integration_provider in _TRACKER_PROVIDERS
            else f"the {settings.integration_provider} provider has no write side"
        )
        result["note"] = (
            f"Written locally only — {why}. A synced item's next sync restores the tracker's "
            "text: paste the draft there by hand (the proposal keeps it)."
        )
    return result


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
        # Approval does something: notify blocker owners / move the plan's items on the
        # tracker (or leave the ADO checklist) / save the retro or release notes / post
        # the standup digest / write the backlog drafts.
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
            result = await _notify_blocker_owners(proposal, approver, db)
            if result.get("sent"):
                proposal.state = "executed"
        elif proposal.type == "retro_digest":
            result = await _save_to_sprint(proposal, db, "retrospective_notes", "save_retro")
            if result.get("saved"):
                proposal.state = "executed"
        elif proposal.type == "sprint_planning":
            result = await _sprint_checklist(proposal, db)
            if _applied(result):
                proposal.state = "executed"
        elif proposal.type == "scope_cut":
            result = await _scope_cut_checklist(proposal, db)
            if _applied(result):
                proposal.state = "executed"
        elif proposal.type == "standup":
            result = await _post_digest(proposal)
            if result.get("pushed"):
                proposal.state = "executed"
        elif proposal.type == "release_notes":
            result = await _save_to_sprint(proposal, db, "release_notes", "save_release_notes")
            if result.get("saved"):
                proposal.state = "executed"
        elif proposal.type == "acceptance_drafts":
            result = await _write_acceptance_drafts(proposal, db)
            if result.get("written"):
                proposal.state = "executed"
        else:
            return
    except Exception as exc:  # noqa: BLE001
        logger.exception("Executing proposal %s failed", proposal.id)
        result = {"error": str(exc)}
    result["executed_at"] = datetime.now(timezone.utc).isoformat()
    proposal.execution_result = {**(proposal.execution_result or {}), **result}
