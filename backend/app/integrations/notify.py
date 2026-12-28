"""One DM fan-out for the watchdogs (issue #74).

Telegram when the member linked a chat id, else Webex by email, else Slack by
email — whichever transport the deployment actually runs.
"""

import logging

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.integrations.slack_client import SlackClient, SlackRecipientError
from app.integrations.telegram_client import TelegramClient
from app.integrations.webex_client import WebexClient, WebexRecipientError, can_deliver, is_reachable
from app.models.team import TeamMember

logger = logging.getLogger(__name__)


async def notify_members(session: AsyncSession, text: str) -> dict:
    """DM every member we can reach: Telegram if linked, else Webex if deliverable, else Slack by email.

    One message per person — Telegram wins when a member has both.
    Returns {"sent": n, "skipped": [reason, ...]}, one reason per member not
    reached: "no_channel" (nothing configured for them), "not_on_webex",
    "not_on_slack" or "not_on_telegram" (the transport refused the address —
    permanent, so skipped rather than retried).
    """
    members = (await session.execute(select(TeamMember))).scalars()
    telegram = TelegramClient(settings.telegram_bot_token) if settings.telegram_bot_token else None
    webex = (
        WebexClient(settings.webex_bot_token, base_url=settings.webex_api_base)
        if settings.webex_bot_token
        else None
    )
    slack = SlackClient(settings.slack_bot_token) if settings.slack_bot_token else None
    sent, skipped = 0, []
    for member in members:
        if telegram and member.telegram_chat_id:
            # A refusal is this member's, not the fan-out's: the watchdogs write
            # their "already alerted" marker only after this returns, so raising
            # would re-DM everyone before them on every beat run. Telegram
            # unreachable still raises — the callers' "next beat run retries".
            try:
                await telegram.send_message(member.telegram_chat_id, text)
            except httpx.HTTPStatusError as exc:
                logger.warning("DM skipped for %s: %s", member.email, exc)
                skipped.append("not_on_telegram")
                continue
        elif webex and can_deliver(member.email):
            try:
                await webex.send_to_email(member.email, text)
            except WebexRecipientError as exc:
                logger.warning("DM skipped for %s: %s", member.email, exc)
                skipped.append("not_on_webex")
                continue
        elif slack and (settings.slack_redirect_to or is_reachable(member.email)):
            try:
                await slack.send_to_email(member.email, text)
            except SlackRecipientError as exc:
                logger.warning("DM skipped for %s: %s", member.email, exc)
                skipped.append("not_on_slack")
                continue
        else:
            skipped.append("no_channel")
            continue
        sent += 1
    return {"sent": sent, "skipped": skipped}
