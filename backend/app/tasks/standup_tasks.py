"""Celery tasks for the standup flow: scheduled start, DMs, and analysis — plus
the Slack and Webex ``/ask`` answers, which run here because the LLM outruns the
webhook window.
"""

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable

import httpx
from celery import Task
from sqlalchemy import select

from app.config import settings
from app.integrations import standup_state
from app.integrations.slack_client import SlackClient, SlackError, SlackRecipientError
from app.integrations.telegram_client import TelegramClient
from app.integrations.webex_client import (
    WebexClient,
    WebexError,
    WebexRecipientError,
    can_deliver,
    is_reachable,
)
from app.models.standup import StandupRound
from app.models.team import TeamMember
from app.services.ask_service import ASK_FAILED, AskService
from app.services.brief_service import BriefService
from app.services.standup_service import QUESTIONS, STEPS, StandupService
from app.tasks.celery_app import celery_app
from app.tasks.db import create_task_session

logger = logging.getLogger(__name__)

_INTRO = "Good morning! 🌅 Time for your daily standup."
_NUDGE = "⏰ Standup closes in ~15 minutes — reply here or in the app. Takes 30 seconds."


async def _deliver_to_member_webex(member: TeamMember, text: str) -> dict:
    """Webex guards + DM for one member. Returns {"sent": True} or {"skipped": reason}."""
    if not settings.webex_bot_token:
        return {"skipped": "webex_not_configured"}
    if not can_deliver(member.email):
        # Synthesized by the ADO sync (on-prem gives DOMAIN\\user, not an email).
        return {"skipped": "no_real_email"}
    client = WebexClient(settings.webex_bot_token, base_url=settings.webex_api_base)
    try:
        await client.send_to_email(member.email, text)
    except WebexRecipientError as exc:
        # Permanent for this member (no Webex account) — don't burn the retries.
        logger.warning("Standup DM skipped for %s: %s", member.email, exc)
        return {"skipped": "not_on_webex"}
    return {"sent": True}


async def _deliver_to_member_slack(member: TeamMember, text: str) -> dict:
    """Slack guards + DM for one member. Returns {"sent": True} or {"skipped": reason}."""
    if not settings.slack_bot_token:
        return {"skipped": "slack_not_configured"}
    if not (settings.slack_redirect_to or is_reachable(member.email)):
        # Synthesized by the ADO sync (on-prem gives DOMAIN\\user, not an email).
        return {"skipped": "no_real_email"}
    text = BriefService.to_slack_text(text)  # **bold** → *bold*, [label](url) → <url|label>
    try:
        await SlackClient(settings.slack_bot_token).send_to_email(member.email, text)
    except SlackRecipientError as exc:
        # Permanent for this member (no Slack account) — don't burn the retries.
        logger.warning("Standup DM skipped for %s: %s", member.email, exc)
        return {"skipped": "not_on_slack"}
    return {"sent": True}


async def _deliver_to_member(member: TeamMember, text: str) -> dict:
    """DM where the member actually is: Telegram when linked, else Webex, else Slack.

    Same order as ``notify.notify_members``. Must agree with the convo key
    ``StandupService.start_round`` arms (#106): the reply comes back on the
    Telegram chat_id, or on the email for Webex and Slack.
    """
    if settings.telegram_bot_token and member.telegram_chat_id:
        # TelegramClient sends no parse_mode: Webex link syntax would render
        # raw. Bare URLs auto-link in every Telegram client.
        # ponytail: regex over two static strings — lift into a shared
        # notify.to_telegram_plain(text) if a third site appears (#107).
        text = re.sub(r"\[([^\]]+)\]\((\S+)\)", r"\1: \2", text)
        try:
            await TelegramClient(settings.telegram_bot_token).send_message(
                member.telegram_chat_id, text
            )
        except httpx.HTTPStatusError as exc:
            # Permanent for this member (blocked the bot, stale chat id) — don't
            # burn the retries. Telegram unreachable still raises (#187's rule).
            logger.warning("Standup DM skipped for %s: %s", member.email, exc)
            return {"skipped": "not_on_telegram"}
        return {"sent": True}
    outcome = await _deliver_to_member_webex(member, text)
    if outcome.get("sent") or not settings.slack_bot_token:
        # Webex delivered, or Slack is not configured either: keep this outcome
        # (when neither is, the reason the result always carried).
        return outcome
    return await _deliver_to_member_slack(member, text)


async def _send_question(round_id: str, member_id: str) -> dict:
    async with create_task_session() as session:
        result = await session.execute(
            select(TeamMember).where(TeamMember.id == member_id)
        )
        member = result.scalar_one_or_none()
        if member is None:
            return {"skipped": "no_member"}

    if settings.app_public_url:
        # Webex can't call back into a LAN deployment, so answers are collected
        # through the in-app form; the DM just carries the personal link.
        link = (
            f"{settings.app_public_url.rstrip('/')}/?standup={round_id}&member={member_id}"
        )
        text = f"{_INTRO}\n\n👉 [Post your update here]({link}) — takes 30 seconds."
    else:
        text = f"{_INTRO}\n\n{QUESTIONS[STEPS[0]]}"
    outcome = await _deliver_to_member(member, text)
    return {"round_id": round_id, "member_id": member_id, **outcome}


async def _start(trigger: str) -> dict:
    async with create_task_session() as session:
        service = StandupService(session)
        round_, members = await service.start_round(trigger=trigger)
        if round_ is None:
            logger.info("Standup skipped: nobody to prompt (everyone out)")
            return {"skipped": "everyone_out"}
        round_id = round_.id
        member_ids = [m.id for m in members]

    # Enqueue one DM per member + a hard cutoff to close/analyze the round.
    for member_id in member_ids:
        send_standup_question.delay(round_id, member_id)
    close_standup_round.apply_async(
        args=[round_id], countdown=settings.standup_cutoff_seconds
    )
    return {"round_id": round_id, "members": len(member_ids)}


async def _close(round_id: str) -> dict:
    async with create_task_session() as session:
        service = StandupService(session)
        round_ = await service.close_and_analyze(round_id)
        return {"round_id": round_id, "status": round_.status}


async def _nudge() -> dict:
    async with create_task_session() as session:
        round_ = (
            await session.execute(
                select(StandupRound)
                .where(StandupRound.status == "collecting")
                .order_by(StandupRound.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if round_ is None:
            return {"skipped": "no_open_round"}
        service = StandupService(session)
        members = await service.members_to_prompt()
        # Having an entry is not having answered: start_round pre-creates one
        # per prompted member. An entry owes nothing once it is completed (all
        # three answers in) or marked out (/skip writes raw_text["skipped"]).
        quiet = {
            e.member_id
            for e in await service.get_entries(round_.id)
            if e.completed or (e.raw_text or {}).get("skipped")
        }
        pending = [m for m in members if m.id not in quiet]
        if not pending:
            return {"skipped": "all_answered"}

    nudged, skipped = 0, []
    for member in pending:
        if settings.app_public_url:
            link = (
                f"{settings.app_public_url.rstrip('/')}"
                f"/?standup={round_.id}&member={member.id}"
            )
            text = f"{_NUDGE}\n\n👉 [Post your update here]({link})"
        else:
            text = _NUDGE
        outcome = await _deliver_to_member(member, text)
        if outcome.get("sent"):
            nudged += 1
        else:
            skipped.append({"member_id": member.id, **outcome})
    return {"round_id": round_.id, "nudged": nudged, "skipped": skipped}


@celery_app.task(bind=True, max_retries=3, autoretry_for=(Exception,), retry_backoff=True)
def send_standup_question(self: Task, round_id: str, member_id: str) -> dict:
    """DM a member the first standup question."""
    return asyncio.run(_send_question(round_id, member_id))


@celery_app.task(bind=True)
def start_scheduled_standup(self: Task) -> dict:
    """Beat-triggered: start a standup round and prompt everyone."""
    logger.info("Starting scheduled standup round")
    return asyncio.run(_start("scheduled"))


@celery_app.task(bind=True, max_retries=2, autoretry_for=(Exception,), retry_backoff=True)
def close_standup_round(self: Task, round_id: str) -> dict:
    """Close collection and analyze (idempotent)."""
    logger.info("Closing standup round %s", round_id)
    return asyncio.run(_close(round_id))


@celery_app.task(bind=True)
def nudge_pending_standup(self: Task) -> dict:
    """Beat-triggered: DM members who haven't answered the open round."""
    logger.info("Nudging pending standup responders")
    return asyncio.run(_nudge())


async def _answer_and_remember(
    key: str, question: str, post: Callable[[str], Awaitable[None]]
) -> dict:
    """The body of a chat ``/ask`` answered off the request (Slack, Webex): answer with
    the last turns, remember this one, hand the answer to ``post`` — which owns its
    transport's errors. ``key`` is the transport's conversation key: a Slack user id,
    a Webex member's email.
    """
    redis = standup_state.get_redis()
    try:
        history = await standup_state.get_ask_history(redis, key)
        try:
            async with create_task_session() as session:
                answer = (await AskService(session).answer(question, history=history))[:4000]
            await standup_state.set_ask_history(
                redis,
                key,
                (history or [])
                + [
                    {"role": "user", "content": question},
                    {"role": "assistant", "content": answer},
                ],
            )
        except Exception:  # noqa: BLE001 - answer the caller, never park the worker
            logger.exception("Chat /ask failed for %s", key)
            answer = ASK_FAILED  # a failed turn is not remembered, as on Telegram
        await post(answer)
        return {"status": "failed" if answer == ASK_FAILED else "answered"}
    finally:
        await redis.aclose()


async def _answer_slack_ask(response_url: str, user_id: str, question: str) -> dict:
    """One Slack ``/ask``: the shared body, the answer replacing the holding line.

    Slack gives a slash command three seconds and the LLM takes longer, so the
    webhook acknowledged already; the answer goes through the ``response_url``
    (``replace_original``, usable for 30 minutes). History is keyed by the Slack
    user id — the same Redis helpers Telegram keys by chat id; the two never collide.
    """

    async def post(answer: str) -> None:
        try:
            await SlackClient(settings.slack_bot_token).respond(
                response_url,
                {"replace_original": True, "response_type": "ephemeral", "text": answer},
            )
        except SlackError as exc:  # an expired response_url: the holding line stays
            logger.warning("Slack /ask answer for %s failed to post: %s", user_id, exc)

    return await _answer_and_remember(user_id, question, post)


async def _answer_webex_ask(room_id: str, email: str, question: str) -> dict:
    """One Webex ``/ask``: the Slack shape with two swaps — the memory is keyed by the
    member's email and the answer is posted to the room the question was asked in
    (a refused send — not live — is logged, not raised: the holding line stays).
    """

    async def post(answer: str) -> None:
        try:
            await WebexClient(
                settings.webex_bot_token, base_url=settings.webex_api_base
            ).send_to_room(room_id, answer)
        except WebexError as exc:
            logger.warning("Webex /ask answer for room %s failed to post: %s", room_id, exc)

    return await _answer_and_remember(email, question, post)


@celery_app.task(bind=True)
def answer_slack_ask(self: Task, response_url: str, user_id: str, question: str) -> dict:
    """Answer a Slack ``/ask`` off the request (the webhook already sent the holding line)."""
    return asyncio.run(_answer_slack_ask(response_url, user_id, question))


@celery_app.task(bind=True)
def answer_webex_ask(self: Task, room_id: str, email: str, question: str) -> dict:
    """Answer a Webex ``/ask`` off the request (the webhook already sent the holding line)."""
    return asyncio.run(_answer_webex_ask(room_id, email, question))
