"""Telegram long-polling bot for standup collection.

Run as a standalone process: ``python -m app.integrations.telegram_bot``.

Responsibilities:
- Long-poll getUpdates (offset persisted in Redis so restarts don't replay).
- ``/start <code>``  -> link a Telegram account to a TeamMember.
- ``/status /confidence /forecast /blockers /groom /team /flow /usage /decisions /report``
  -> the read commands in ``commands.py`` (linked chats only).
- ``/approve <id> [reason]`` / ``/reject <id> <reason>`` -> decide one of those from chat (linked chats only).
- ``/skip [reason]`` -> mark yourself out of the open standup round (no nudges, not missing).
- ``/off <from> [<to>] [note]`` -> record your own time off (today | tomorrow | YYYY-MM-DD).
- ``/ask <question>`` / ``/reset`` -> free-text Q&A over the live snapshot (linked chats only).
- ``/help``          -> list commands.
- plain text          -> answer to the current standup question.

All DB / conversation logic lives in StandupService/BriefService; this module
is just the transport loop + routing.
"""

import asyncio
import logging
import re
from typing import Any
from uuid import UUID

from sqlalchemy import String, cast, select

from app.api.v1.agent import _DECISION_INVALIDATION
from app.api.v1.exec import _summary, _task_id, linked_runs, task_titles
from app.config import settings
from app.integrations import standup_state
from app.integrations.commands import READ_COMMANDS, run_command
from app.integrations.telegram_client import TelegramClient
from app.models.proposal import Proposal
from app.services.ask_service import ASK_FAILED, ASK_USAGE, RESET_REPLY, AskService
from app.services.proposal_executor import apply_decision
from app.services.standup_service import StandupService
from app.services.team_service import TeamService
from app.tasks.db import create_task_session
from app.ws.publisher import publish_event

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

_BACKOFF_START = 1.0
_BACKOFF_MAX = 30.0

_LINK_HINT = (
    "👋 This chat isn't linked yet. Generate a code in the app and send "
    "/start <code>."
)

_DECISION_USAGE = {
    "/approve": "Usage: /approve <id> [reason] — ids are listed by /decisions",
    "/reject": "Usage: /reject <id> <reason>",
}


def _parse_decision(text: str) -> tuple[str, str, str] | None:
    """``/approve #a1b2c3d4 ship it`` -> ``("approve", "a1b2c3d4", "ship it")``.

    The id is the leading hex of a uuid (4–32 chars, case-insensitive, ``#``
    optional). ``None`` when malformed; the caller answers with the usage line.
    """
    parts = text.split(maxsplit=2)
    if len(parts) < 2:
        return None
    action = parts[0].split("@")[0].lstrip("/").lower()
    short = parts[1].lstrip("#").lower()
    reason = parts[2].strip() if len(parts) > 2 else ""
    if action not in ("approve", "reject") or not re.fullmatch(r"[0-9a-f]{4,32}", short):
        return None
    if action == "reject" and not reason:
        return None
    return action, short, reason


def _tracker_line(proposal: Proposal) -> str:
    """What #150 moved on the tracker, for a chat approver: the counts, and the
    refs that still need a human — the web receipt lists them with the reason,
    chat has no list, so each ref carries it: "#78 (not on the tracker)" is a
    typo to fix, "#79 (404 Not Found)" a row to move by hand."""
    result: dict[str, Any] = proposal.execution_result or {}
    if result.get("action") != "apply_in_tracker":
        return ""
    direction = "out of" if proposal.type == "scope_cut" else "into"
    why: dict[str, str] = {}
    for row in [*result.get("skipped", []), *result.get("failed", [])]:
        ref, _, reason = row.partition(": ")  # a ref never has ": ", an exception may
        reason = reason.removeprefix("error: ")  # the row already says it failed
        why[ref] = reason if len(reason) <= 60 else reason[:57] + "…"  # an httpx error carries a URL
    left = [f"{i['item']} ({why[i['item']]})" if i["item"] in why else i["item"] for i in result["items"]]
    line = (
        f"\n↗ Moved {len(result['moved'])} item(s) {direction} {result['targetSprint']} "
        f"on {settings.integration_provider}"
    )
    if left:
        line += f" — still to move by hand: {', '.join(left)}"
    return line


async def decide_from_chat(session, text: str, command: str, reviewer: str) -> str:
    """Resolve the short id against pending proposals, apply, publish, reply.

    Also the Slack buttons' path (the webhook builds the same ``/approve #id`` text).
    """
    parsed = _parse_decision(text)
    if parsed is None:
        return _DECISION_USAGE[command]
    action, short, reason = parsed
    rows = (
        await session.execute(
            select(Proposal).where(
                Proposal.state == "pending_review",
                cast(Proposal.id, String).startswith(short),
            )
        )
    ).scalars().all()
    if not rows:
        return f"No pending proposal #{short} — run /decisions"
    if len(rows) > 1:
        return f"Ambiguous #{short} — use more characters"
    runs = await linked_runs(session, rows)
    titles = await task_titles(session, rows, runs)
    run = runs.get(rows[0].id)
    task_id = _task_id(rows[0], run)
    # The sentence /decisions showed.
    summary = _summary(rows[0], run, titles.get(task_id) if task_id else None)
    proposal = await apply_decision(
        session, UUID(rows[0].id), approve=action == "approve", reason=reason, reviewer=reviewer
    )
    await publish_event(_DECISION_INVALIDATION)
    verb = "✅ Approved" if action == "approve" else "🚫 Rejected"
    return f"{verb} #{short} — {summary}{_tracker_line(proposal)}"


async def handle_update(update: dict, client: TelegramClient) -> None:
    """Route a single Telegram update."""
    message = update.get("message")
    if not message:
        return  # ignore non-message updates (edited, channel posts, etc.)

    chat_id = str(message["chat"]["id"])
    text = (message.get("text") or "").strip()
    username = message.get("from", {}).get("username")
    if not text:
        return

    async with create_task_session() as session:
        service = StandupService(session)

        if text.startswith("/start"):
            parts = text.split(maxsplit=1)
            code = parts[1].strip() if len(parts) > 1 else ""
            reply = await service.link_member(code, chat_id, username)
            await client.send_message(chat_id, reply)
            return

        if text.startswith("/"):
            command = text.split(maxsplit=1)[0].split("@")[0]
            if command in READ_COMMANDS:
                reply = (
                    _LINK_HINT
                    if await service.member_for_chat(chat_id) is None
                    else await run_command(session, text)
                )
            elif command in _DECISION_USAGE:
                member = await service.member_for_chat(chat_id)
                if member is None:
                    reply = _LINK_HINT
                else:
                    reply = await decide_from_chat(session, text, command, member.name)
            elif command == "/skip":
                if await service.member_for_chat(chat_id) is None:
                    reply = _LINK_HINT
                else:
                    parts = text.split(maxsplit=1)
                    reason = parts[1].strip() if len(parts) > 1 else ""
                    reply = await service.mark_skipped(chat_id, reason)
            elif command == "/off":
                member = await service.member_for_chat(chat_id)
                if member is None:
                    reply = _LINK_HINT
                else:
                    reply = await TeamService(session).record_time_off(
                        member, text.partition(" ")[2]
                    )
            elif command == "/ask":
                if await service.member_for_chat(chat_id) is None:
                    reply = _LINK_HINT
                else:
                    parts = text.split(maxsplit=1)
                    if len(parts) < 2 or not parts[1].strip():
                        reply = ASK_USAGE
                    else:
                        question = parts[1].strip()
                        redis = standup_state.get_redis()
                        try:
                            history = await standup_state.get_ask_history(redis, chat_id)
                            answer = await AskService(session).answer(
                                question, history=history
                            )
                            reply = answer[:4000]  # stay under Telegram's 4096-char cap
                            await standup_state.set_ask_history(
                                redis,
                                chat_id,
                                (history or [])
                                + [
                                    {"role": "user", "content": question},
                                    {"role": "assistant", "content": reply},
                                ],
                            )
                        except Exception:  # noqa: BLE001 - one bad update must not kill the loop
                            logger.exception("AskService failed for chat %s", chat_id)
                            reply = ASK_FAILED
                        finally:
                            await redis.aclose()
            elif command == "/reset":
                if await service.member_for_chat(chat_id) is None:
                    reply = _LINK_HINT
                else:
                    r = standup_state.get_redis()
                    try:
                        await standup_state.delete_ask_history(r, chat_id)
                    finally:
                        await r.aclose()
                    reply = RESET_REPLY
            else:  # /help and unknown commands — ungated, as today
                reply = await run_command(session, text)
            await client.send_message(chat_id, reply)
            return

        # Otherwise treat as an answer to the active standup question.
        result = await service.record_answer(chat_id, text)
        if result.reply:
            await client.send_message(chat_id, result.reply)
        if result.round_complete and result.round_id:
            from app.tasks.standup_tasks import close_standup_round

            close_standup_round.delay(result.round_id)


async def run_polling() -> None:
    client = TelegramClient(settings.telegram_bot_token)
    redis = standup_state.get_redis()
    offset = await standup_state.get_offset(redis)
    backoff = _BACKOFF_START
    logger.info("Telegram bot polling started (offset=%s)", offset)

    while True:
        try:
            updates = await client.get_updates(offset=offset, timeout=30)
            backoff = _BACKOFF_START  # reset after a successful poll
            for update in updates:
                offset = update["update_id"] + 1
                try:
                    await handle_update(update, client)
                except Exception:  # noqa: BLE001 - one bad update must not kill the loop
                    logger.exception("Error handling update %s", update.get("update_id"))
                await standup_state.set_offset(redis, offset)
        except Exception:  # noqa: BLE001 - network/API errors: back off and retry
            logger.exception("Polling error; backing off %.1fs", backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, _BACKOFF_MAX)


def main() -> None:
    if not settings.telegram_bot_token:
        logger.warning("TELEGRAM_BOT_TOKEN not set; telegram bot exiting.")
        return
    asyncio.run(run_polling())


if __name__ == "__main__":
    main()
