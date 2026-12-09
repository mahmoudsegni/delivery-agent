"""Inbound webhooks: external systems poke us instead of waiting for a poll."""

import hashlib
import hmac
import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.integrations.commands import run_command
from app.integrations.webex_client import WebexClient
from app.models.team import TeamMember
from app.tasks.tfs_tasks import sync_tfs_tasks

router = APIRouter(prefix="/webhooks", tags=["webhooks"])


@router.post("/github", status_code=202)
async def github_webhook(request: Request) -> dict[str, str]:
    """Signed GitHub event → schedule a backlog sync (issue #84).

    Only the signature is checked; the payload is never parsed because the
    sync re-fetches everything from the API anyway.
    """
    if settings.integration_provider != "github" or not settings.github_webhook_secret:
        raise HTTPException(503, "GitHub provider or webhook secret not configured")
    body = await request.body()
    expected = "sha256=" + hmac.new(
        settings.github_webhook_secret.encode(), body, hashlib.sha256
    ).hexdigest()
    # Compare bytes: a non-ASCII header would make compare_digest raise on str.
    if not hmac.compare_digest(
        request.headers.get("X-Hub-Signature-256", "").encode(), expected.encode()
    ):
        raise HTTPException(401, "Bad signature")
    sync_tfs_tasks.delay()
    return {"status": "sync_scheduled"}


@router.post("/webex")
async def webex_webhook(request: Request, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    """Signed Webex ``messages.created`` → answer a read command in that room (#112).

    Identity is the sender's email, matched case-insensitively against
    ``TeamMember.email`` — no linking flow. Everything runs inline: Webex wants
    a 2xx within seconds and every read command is a few DB queries.
    """
    if not (settings.webex_bot_token and settings.webex_webhook_secret and settings.app_public_url):
        raise HTTPException(
            503, "Webex inbound not configured (WEBEX_BOT_TOKEN + WEBEX_WEBHOOK_SECRET + APP_PUBLIC_URL)"
        )
    body = await request.body()
    expected = hmac.new(settings.webex_webhook_secret.encode(), body, hashlib.sha1).hexdigest()
    # Compare bytes: a non-ASCII header would make compare_digest raise on str.
    if not hmac.compare_digest(
        request.headers.get("X-Spark-Signature", "").encode(), expected.encode()
    ):
        raise HTTPException(401, "Bad signature")
    event = json.loads(body)
    if event.get("resource") != "messages" or event.get("event") != "created":
        return {"ignored": True}
    client = WebexClient(settings.webex_bot_token, base_url=settings.webex_api_base)
    msg = await client.get_message(event["data"]["id"])
    email = msg.get("personEmail", "")
    if email == settings.webex_bot_email:  # our own reply re-fires this webhook
        return {"ignored": True}
    text = msg["text"].strip()
    if not text.startswith("/"):
        return {"ignored": True}
    member = (
        await db.execute(select(TeamMember).where(func.lower(TeamMember.email) == email.lower()))
    ).scalar_one_or_none()
    if member is None:
        await client.send_to_room(
            msg["roomId"], "No team member with that email — add it on the Team page."
        )
        return {"status": "unknown_member"}
    await client.send_to_room(msg["roomId"], await run_command(db, text))
    return {"status": "handled"}
