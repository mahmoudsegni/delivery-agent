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
    """Minimal async wrapper over the Slack Web API (``chat.postMessage``, DMs by email, inbound identity)."""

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
        self._headers = {"Authorization": f"Bearer {self._token}"}

    @staticmethod
    def _checked(resp: httpx.Response) -> dict[str, Any]:
        if resp.status_code != 200:
            raise SlackError(resp.status_code, resp.text)
        body = resp.json()
        if not body.get("ok"):
            error = str(body.get("error", "unknown"))
            if error in _RECIPIENT_ERRORS:
                raise SlackRecipientError(404, error)
            raise SlackError(resp.status_code, error)
        return body

    async def _post(
        self, path: str, payload: dict[str, Any], *, dm: bool = False
    ) -> dict[str, Any]:
        # Fail-closed: nothing leaves the box until SLACK_LIVE=true — except a DM
        # in test mode, which only ever reaches SLACK_REDIRECT_TO.
        if not settings.slack_live and not (dm and settings.slack_redirect_to):
            raise SlackRecipientError(403, "blocked: set SLACK_LIVE=true to post")
        async with httpx.AsyncClient(timeout=self._timeout, transport=self._transport) as client:
            resp = await client.post(f"{self._base}/{path}", json=payload, headers=self._headers)
        return self._checked(resp)

    async def _get(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        # No live gate: reads are safe (the webhook only identifies a user Slack
        # just told us about).
        async with httpx.AsyncClient(timeout=self._timeout, transport=self._transport) as client:
            resp = await client.get(f"{self._base}/{path}", params=params, headers=self._headers)
        return self._checked(resp)

    async def post_message(self, channel: str, text: str) -> dict[str, Any]:
        """Post mrkdwn text to a channel id."""
        return await self._post("chat.postMessage", {"channel": channel, "text": text})

    async def send_to_email(self, email: str, text: str) -> dict[str, Any]:
        """DM a member by email: users.lookupByEmail → conversations.open → chat.postMessage.

        With ``SLACK_REDIRECT_TO`` set (test mode) the DM goes to that address
        instead, labelled with who it was meant for — the Webex twin's rule.
        """
        if settings.slack_redirect_to and email != settings.slack_redirect_to:
            text = f"🧪 _Test mode — meant for {email}_\n\n{text}"
            email = settings.slack_redirect_to
        user = await self._post("users.lookupByEmail", {"email": email}, dm=True)
        dm = await self._post("conversations.open", {"users": user["user"]["id"]}, dm=True)
        return await self._post(
            "chat.postMessage", {"channel": dm["channel"]["id"], "text": text}, dm=True
        )

    async def get_email(self, user_id: str) -> str:
        """A Slack user's email (``users.info``) — inbound identity, the Webex ``personEmail`` equivalent.

        ``""`` when Slack has no email for the user; raises ``SlackError`` when the call fails.
        """
        user = (await self._get("users.info", {"user": user_id})).get("user") or {}
        return str((user.get("profile") or {}).get("email") or "")

    async def respond(self, response_url: str, payload: dict[str, Any]) -> None:
        """POST to a payload's ``response_url``: no token, no ``ok`` envelope — a webhook back to where the interaction happened.

        Not live-gated here: the Slack webhook checks ``settings.slack_live`` before it processes anything.
        """
        async with httpx.AsyncClient(timeout=self._timeout, transport=self._transport) as client:
            resp = await client.post(response_url, json=payload)
        if resp.status_code != 200:
            raise SlackError(resp.status_code, resp.text)

    async def open_view(self, trigger_id: str, view: dict[str, Any]) -> dict[str, Any]:
        """Open a modal (``views.open``). A ``trigger_id`` lives three seconds and
        is single-use, so the caller opens the form before anything slower."""
        return await self._post("views.open", {"trigger_id": trigger_id, "view": view})
