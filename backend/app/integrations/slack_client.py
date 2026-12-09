"""Thin async Slack Web API client (httpx) — the morning brief to one channel, DMs by email.

Sibling of ``webex_client.py``: same exception split, same fail-closed gate
(``settings.slack_live``), no SDK. Slack answers 200 even when a call is
refused, so the body's ``ok`` flag — not the status — tells a wrong channel
from a wrong token.
"""

from typing import Any

import httpx

from app.config import settings

# Permanent for this target: retrying will not make the channel appear.
_RECIPIENT_ERRORS = {"channel_not_found", "not_in_channel", "users_not_found"}


class SlackError(Exception):
    """Non-200 response, or a Slack body with ``ok=false``."""

    def __init__(self, status_code: int, body: str) -> None:
        super().__init__(f"Slack API error {status_code}: {body[:500]}")
        self.status_code = status_code
        self.body = body


class SlackRecipientError(SlackError):
    """The channel does not exist / the bot is not in it.

    Split out from ``SlackError`` because it is *permanent*: send tasks use
    ``autoretry_for=(Exception,)`` and must not spend retries on it.
    """


class SlackClient:
    """Minimal async wrapper over the Slack Web API (``chat.postMessage``, DMs by email)."""

    def __init__(
        self,
        token: str,
        base_url: str = "https://slack.com/api",
        timeout: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._token = token
        self._base = base_url.rstrip("/")
        self._timeout = timeout
        self._transport = transport  # tests inject httpx.MockTransport

    async def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        # Fail-closed: nothing leaves the box until SLACK_LIVE=true.
        if not settings.slack_live:
            raise SlackRecipientError(403, "blocked: set SLACK_LIVE=true to post")
        async with httpx.AsyncClient(timeout=self._timeout, transport=self._transport) as client:
            resp = await client.post(
                f"{self._base}/{path}",
                json=payload,
                headers={"Authorization": f"Bearer {self._token}"},
            )
        if resp.status_code != 200:
            raise SlackError(resp.status_code, resp.text)
        body = resp.json()
        if not body.get("ok"):
            error = str(body.get("error", "unknown"))
            if error in _RECIPIENT_ERRORS:
                raise SlackRecipientError(404, error)
            raise SlackError(resp.status_code, error)
        return body

    async def post_message(self, channel: str, text: str) -> dict[str, Any]:
        """Post mrkdwn text to a channel id."""
        return await self._post("chat.postMessage", {"channel": channel, "text": text})

    async def send_to_email(self, email: str, text: str) -> dict[str, Any]:
        """DM a member by email: users.lookupByEmail → conversations.open → chat.postMessage."""
        user = await self._post("users.lookupByEmail", {"email": email})
        dm = await self._post("conversations.open", {"users": user["user"]["id"]})
        return await self._post("chat.postMessage", {"channel": dm["channel"]["id"], "text": text})
