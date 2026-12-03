"""Inbound webhooks: external systems poke us instead of waiting for a poll."""

import hashlib
import hmac

from fastapi import APIRouter, HTTPException, Request

from app.config import settings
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
