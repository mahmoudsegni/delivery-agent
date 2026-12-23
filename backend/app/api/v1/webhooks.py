"""Inbound webhooks: external systems poke us instead of waiting for a poll."""

import base64
import binascii
import hashlib
import hmac
import json
import logging
import re
import time
import urllib.parse
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.exec import DecisionItem, decision_items
from app.config import settings
from app.database import get_db
from app.integrations import standup_state
from app.integrations.commands import (
    _DECISION_CAP,
    _HELP_TEXT,
    READ_COMMANDS,
    _decision_row,
    run_command,
)
from app.integrations.slack_client import SlackClient, SlackError
from app.integrations.telegram_bot import _DECISION_USAGE, decide_from_chat
from app.integrations.webex_client import WebexClient
from app.models.team import TeamMember
from app.services.ask_service import ASK_USAGE, RESET_REPLY
from app.services.brief_service import BriefService
from app.services.standup_service import StandupService
from app.services.team_service import TeamService
from app.tasks.standup_tasks import answer_slack_ask, answer_webex_ask, close_standup_round
from app.tasks.tfs_tasks import sync_tfs_tasks

router = APIRouter(prefix="/webhooks", tags=["webhooks"])

logger = logging.getLogger(__name__)

_TEAM_PAGE_HINT = "No team member with that email — add it on the Team page."


async def _verify(
    request: Request, secret: str, header: str, prefix: str, digest=hashlib.sha256
) -> bytes:
    """401 unless request[header] == prefix + HMAC(raw body, secret); returns the body.

    One verifier for the provider webhooks (GitHub, Jira, Linear: HMAC-SHA256)
    and the Webex route (HMAC-SHA1). Compare bytes: a non-ASCII header would
    make compare_digest raise on str.
    """
    body = await request.body()
    expected = prefix + hmac.new(secret.encode(), body, digest).hexdigest()
    if not hmac.compare_digest(
        request.headers.get(header, "").encode(), expected.encode()
    ):
        raise HTTPException(401, "Bad signature")
    return body


@router.post("/github", status_code=202)
async def github_webhook(request: Request) -> dict[str, str]:
    """Signed GitHub event → schedule a backlog sync (issue #84).

    Only the signature is checked; the payload is never parsed because the
    sync re-fetches everything from the API anyway.
    """
    if settings.integration_provider != "github" or not settings.github_webhook_secret:
        raise HTTPException(503, "GitHub provider or webhook secret not configured")
    await _verify(request, settings.github_webhook_secret, "X-Hub-Signature-256", "sha256=")
    sync_tfs_tasks.delay()
    return {"status": "sync_scheduled"}


@router.post("/jira", status_code=200)
async def jira_webhook(request: Request) -> dict[str, str]:
    """Signed Jira admin webhook → schedule a backlog sync (the #84 shape).

    ``X-Hub-Signature: sha256=<hex>`` (WebSub's ``method=signature``). Only the
    signature is checked; the payload is never parsed.
    """
    if settings.integration_provider != "jira" or not settings.jira_webhook_secret:
        raise HTTPException(503, "Jira provider or webhook secret not configured")
    await _verify(request, settings.jira_webhook_secret, "X-Hub-Signature", "sha256=")
    # ponytail: like every provider route, one sync per event — a Jira bulk edit
    # queues one each; coalesce (a Redis "sync pending" flag) if that floods the worker.
    sync_tfs_tasks.delay()
    return {"status": "sync_scheduled"}


@router.post("/linear", status_code=200)
async def linear_webhook(request: Request) -> dict[str, str]:
    """Signed Linear webhook → schedule a backlog sync (the #84 shape).

    ``Linear-Signature: <hex>``, no prefix. 200 because Linear counts any other
    status as a failed delivery and retries it three times.
    """
    if settings.integration_provider != "linear" or not settings.linear_webhook_secret:
        raise HTTPException(503, "Linear provider or webhook secret not configured")
    await _verify(request, settings.linear_webhook_secret, "Linear-Signature", "")
    sync_tfs_tasks.delay()
    return {"status": "sync_scheduled"}


def _shared_secret_ok(headers: Mapping[str, str], secret: str, header: str) -> bool:
    """``header: <secret>``, or HTTP Basic whose password is the secret (username ignored).

    For the vendors that sign nothing (Azure DevOps Service Hooks): a static shared
    secret authenticates the *sender*, not the body — it rides the subscription's
    custom header or its basic-auth password. Bytes for compare_digest: a non-ASCII
    header would make it raise on str.
    """
    expected = secret.encode()
    supplied = headers.get(header, "").encode()
    if supplied and hmac.compare_digest(supplied, expected):
        return True
    scheme, _, encoded = headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "basic":
        return False
    try:
        _, sep, password = base64.b64decode(encoded.strip(), validate=True).partition(b":")
    except (binascii.Error, ValueError):
        return False
    return bool(sep) and hmac.compare_digest(password, expected)


@router.post("/azure-devops")
async def azure_devops_webhook(request: Request) -> dict[str, str]:
    """An Azure DevOps service hook → schedule a backlog sync (the #84 shape).

    ADO's Web Hooks consumer has no HMAC: the subscription carries
    ``TFS_WEBHOOK_SECRET`` in a custom ``X-DevOps-Secret`` header or as its
    basic-auth password. 200 — anything else shows as a failed delivery in the
    subscription's History. Like the signed routes, the payload is never read.
    """
    if settings.integration_provider != "tfs" or not settings.tfs_webhook_secret:
        raise HTTPException(503, "Azure DevOps provider or webhook secret not configured")
    if not _shared_secret_ok(request.headers, settings.tfs_webhook_secret, "X-DevOps-Secret"):
        raise HTTPException(401, "Bad shared secret")
    # ponytail: like every provider route, one sync per event — a bulk edit fires
    # one event per item; coalesce (a Redis "sync pending" flag) if that floods the worker.
    sync_tfs_tasks.delay()
    return {"status": "sync_scheduled"}


def _gitlab_signed_ok(request: Request, body: bytes, token: str) -> bool:
    """Standard Webhooks: ``webhook-signature: v1,<base64>`` = HMAC-SHA256 over
    ``"{webhook-id}.{webhook-timestamp}.{body}"`` with the base64-decoded ``whsec_`` key.

    The header may list several space-separated signatures; any may match. Bytes
    for compare_digest: a non-ASCII header would make it raise on str.
    """
    try:
        key = base64.b64decode(token.removeprefix("whsec_"), validate=True)
    except (binascii.Error, ValueError):
        return False
    # A bare "whsec_" is an EMPTY key — a client that knows the scheme could sign with it.
    if not key:
        return False
    headers = request.headers
    head = f"{headers.get('webhook-id', '')}.{headers.get('webhook-timestamp', '')}.".encode()
    expected = b"v1," + base64.b64encode(hmac.new(key, head + body, hashlib.sha256).digest())
    return any(
        hmac.compare_digest(sig.encode(), expected)
        for sig in headers.get("webhook-signature", "").split(" ")
    )


@router.post("/gitlab")
async def gitlab_webhook(request: Request) -> dict[str, str]:
    """A GitLab issue event → schedule a backlog sync (the #84 shape).

    Settings → Webhooks, tick *Issues events* (newer GitLab: *Work item events*;
    the header is ``X-Gitlab-Event: Issue Hook`` — an open, close, reopen or edit,
    and a label or milestone change is an edit). ``GITLAB_WEBHOOK_SECRET`` is the
    webhook's secret token (``X-Gitlab-Token``, the ADO shape) or its ``whsec_``
    signing token (``webhook-signature`` HMAC). 200 — GitLab counts anything else
    as a failure and disables the webhook after four in a row. No skew check: a
    replay only queues one more idempotent sync. The payload is never parsed.
    """
    if settings.integration_provider != "gitlab" or not settings.gitlab_webhook_secret:
        raise HTTPException(503, "GitLab provider or webhook secret not configured")
    secret = settings.gitlab_webhook_secret
    if secret.startswith("whsec_"):
        if not _gitlab_signed_ok(request, await request.body(), secret):
            raise HTTPException(401, "Bad signature")
    elif not _shared_secret_ok(request.headers, secret, "X-Gitlab-Token"):
        raise HTTPException(401, "Bad shared secret")
    # ponytail: like every provider route, one sync per event — a bulk edit fires
    # one event per issue; coalesce (a Redis "sync pending" flag) if that floods the worker.
    sync_tfs_tasks.delay()
    return {"status": "sync_scheduled"}


@router.post("/webex")
async def webex_webhook(request: Request, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    """Signed Webex ``messages.created`` → answer a command in that room (#112, #134),
    or record a DM's plain text as the standup answer (#119's Slack rule).

    Identity is the sender's email, matched case-insensitively against
    ``TeamMember.email`` — no linking flow. Everything runs inline: Webex wants
    a 2xx within seconds and every command is a few DB queries — only ``/ask``
    outruns the window, and answers from the worker a moment later.
    """
    if not (settings.webex_bot_token and settings.webex_webhook_secret and settings.app_public_url):
        raise HTTPException(
            503, "Webex inbound not configured (WEBEX_BOT_TOKEN + WEBEX_WEBHOOK_SECRET + APP_PUBLIC_URL)"
        )
    body = await _verify(
        request, settings.webex_webhook_secret, "X-Spark-Signature", "", hashlib.sha1
    )
    event = json.loads(body)
    if event.get("resource") != "messages" or event.get("event") != "created":
        return {"ignored": True}
    client = WebexClient(settings.webex_bot_token, base_url=settings.webex_api_base)
    msg = await client.get_message(event["data"]["id"])
    email = msg.get("personEmail", "")
    if email == settings.webex_bot_email:  # our own reply re-fires this webhook
        return {"ignored": True}
    text = msg["text"].strip()
    is_command = text.startswith("/")
    # Commands are heard in any room; plain text is a standup answer only in the DM the
    # question was asked in — the bot hears every group message, and chatter is not an answer.
    if not text or not (is_command or msg.get("roomType") == "direct"):
        return {"ignored": True}
    member = (
        await db.execute(select(TeamMember).where(func.lower(TeamMember.email) == email.lower()))
    ).scalar_one_or_none()
    if member is None:
        await client.send_to_room(msg["roomId"], _TEAM_PAGE_HINT)
        return {"status": "unknown_member"}
    if not is_command:
        result = await StandupService(db).record_answer(member.email, text)
        if result.reply:
            await client.send_to_room(msg["roomId"], result.reply)
        if result.round_complete and result.round_id:
            close_standup_round.delay(result.round_id)
        return {"status": "handled"}
    await client.send_to_room(msg["roomId"], await _webex_command(db, member, msg["roomId"], text))
    return {"status": "handled"}


_WEBEX_HELP = "\n".join(
    line for line in _HELP_TEXT.splitlines() if not line.startswith("/start")
)
# The LLM outruns the webhook window (Slack's three seconds, Webex's few): this
# goes back at once and the worker posts the answer — Slack through the
# response_url, Webex to the room.
_ASK_HOLDING = "Thinking — the answer replaces this line in a moment."


async def _forget_ask(key: str) -> str:
    """``/reset`` for one conversation key (a Slack user id, a Webex member's email)."""
    r = standup_state.get_redis()
    try:
        await standup_state.delete_ask_history(r, key)
    finally:
        await r.aclose()
    return RESET_REPLY


async def _webex_command(db: AsyncSession, member: TeamMember, room_id: str, text: str) -> str:
    """The reply to one Webex command from a known member; the caller posts it to the room."""
    command, _, rest = text.partition(" ")
    rest = rest.strip()
    if command in ("/approve", "/reject"):
        return await decide_from_chat(db, text, command, member.name)
    if command == "/skip":
        return await StandupService(db).mark_member_skipped(member, rest)
    if command == "/off":
        return await TeamService(db).record_time_off(member, rest)
    if command == "/ask":
        if not rest:
            return ASK_USAGE
        # Memory keyed by the member's email — what every Webex path resolves to.
        answer_webex_ask.delay(room_id, member.email, rest)
        return _ASK_HOLDING
    if command == "/reset":
        return await _forget_ask(member.email)
    if command == "/help":
        return _WEBEX_HELP
    return await run_command(db, text)


# --- Slack inbound (issue #120): one Request URL serves the three shapes Slack
# posts, all signed the same way — the url_verification handshake (JSON), slash
# commands (form) and interactivity payloads (form, payload=<json>).

_SLACK_MAX_SKEW = 300  # seconds between Slack's timestamp header and now (its own replay advice)
_SLACK_NOT_LIVE = "Delivery Agent is not live on Slack yet — set SLACK_LIVE=true."
_SLACK_RECEIPT_FOOTER = "_Run /decisions again for the rest of the queue._"
_SLACK_KNOWN = READ_COMMANDS | {"/help", "/skip", "/off", "/ask", "/reset"}
# What Slack does not answer: linking, and typed approvals — the buttons decide (#120).
_TELEGRAM_ONLY = ("/start", "/approve", "/reject")
_SLACK_HELP = "\n".join(
    line for line in _HELP_TEXT.splitlines() if not line.startswith(_TELEGRAM_ONLY)
)
_DENY_FORM_FAILED = (
    "Couldn't open the reason form — try again in a moment, or deny it on the Proposals page."
)


def _slack_command_name(form: dict[str, list[str]]) -> tuple[str, str]:
    """``(command, what follows it)``: ``("/skip", "out sick")`` from a per-command
    slash command, or from one command that fronts them all ("/da skip out sick")."""
    command = form.get("command", [""])[0].strip()
    text = form.get("text", [""])[0].strip()
    if command in _SLACK_KNOWN:
        return command, text
    first = text.split(maxsplit=1)
    if first and f"/{first[0]}" in _SLACK_KNOWN:
        return f"/{first[0]}", first[1] if len(first) > 1 else ""
    return command, text


def slack_signature(secret: str, timestamp: str, body: bytes) -> str:
    """``v0=`` + HMAC-SHA256(secret, ``v0:{timestamp}:{raw body}``) — Slack's published recipe."""
    return "v0=" + hmac.new(
        secret.encode(), f"v0:{timestamp}:".encode() + body, hashlib.sha256
    ).hexdigest()


def _decision_message(items: list[DecisionItem], now: datetime) -> tuple[str, list[dict[str, Any]]]:
    """(fallback text, Block Kit blocks): header + one row per item, buttons on the decidable rows."""
    if not items:
        text = "Nothing waiting on you 🎉"
        return text, [{"type": "section", "text": {"type": "mrkdwn", "text": text}}]
    header = f"📥 {sum(1 for d in items if d.state == 'pending_review')} waiting on you"
    lines = [header]
    blocks: list[dict[str, Any]] = [{"type": "section", "text": {"type": "mrkdwn", "text": header}}]
    for d in items[:_DECISION_CAP]:
        row = _decision_row(d, now)
        lines.append(row)
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": row}})
        if d.state == "pending_review":  # an approved PR waits for a merge, not a chat decision
            short = d.id[:8]
            blocks.append(
                {
                    "type": "actions",
                    "elements": [
                        {
                            "type": "button",
                            "style": style,
                            "action_id": f"{verb}:{short}",
                            "text": {"type": "plain_text", "text": label},
                        }
                        for verb, label, style in (
                            ("approve", "Approve", "primary"),
                            ("reject", "Deny", "danger"),
                        )
                    ],
                }
            )
    if len(items) > _DECISION_CAP:
        more = f"+{len(items) - _DECISION_CAP} more"
        lines.append(more)
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": more}})
    return "\n".join(lines)[:4000], blocks


async def _member_for_slack_user(
    db: AsyncSession, client: SlackClient, user_id: str
) -> TeamMember | None:
    """The member behind a Slack user id: ``users.info`` → email → case-insensitive match (as Webex)."""
    try:
        email = await client.get_email(user_id)
    except SlackError:
        email = ""
    if not email:
        return None
    return (
        await db.execute(select(TeamMember).where(func.lower(TeamMember.email) == email.lower()))
    ).scalar_one_or_none()


async def _slack_command(db: AsyncSession, form: dict[str, list[str]]) -> dict[str, Any]:
    """A slash command answers ephemeral (only the caller sees it): ``/decisions`` with its
    buttons, the Slack help, a read through the shared ``run_command`` (#125), ``/skip``,
    ``/off``, ``/reset`` — and ``/ask``, whose answer the worker posts a moment later."""
    if form.get("ssl_check"):  # Slack's certificate probe: confirm receipt, nothing else
        return {}
    client = SlackClient(settings.slack_bot_token)
    member = await _member_for_slack_user(db, client, form["user_id"][0])
    if member is None:
        return {"response_type": "ephemeral", "text": _TEAM_PAGE_HINT}
    command, rest = _slack_command_name(form)
    if command == "/decisions":
        text, blocks = _decision_message(await decision_items(db), datetime.now(timezone.utc))
        return {"response_type": "ephemeral", "text": text, "blocks": blocks}
    if command == "/skip":
        reply = await StandupService(db).mark_member_skipped(member, rest)
    elif command == "/off":
        reply = await TeamService(db).record_time_off(member, rest)
    elif command == "/ask":
        if not rest:
            return {"response_type": "ephemeral", "text": ASK_USAGE}
        # The caller is resolved; the worker answers through the response_url
        # (replace_original) and remembers the turn under the Slack user id.
        answer_slack_ask.delay(form["response_url"][0], form["user_id"][0], rest)
        return {"response_type": "ephemeral", "text": _ASK_HOLDING}
    elif command == "/reset":
        reply = await _forget_ask(form["user_id"][0])
    else:
        reply = _SLACK_HELP if command == "/help" else await run_command(
            db, command, brief_text=BriefService.to_slack_text
        )
    return {"response_type": "ephemeral", "text": reply}


def _deny_view(short: str) -> dict[str, Any]:
    """The reason form for one proposal: a required multiline input, the id in
    ``private_metadata`` (shown to nobody, returned on submission)."""
    return {
        "type": "modal",
        "callback_id": "deny",
        "title": {"type": "plain_text", "text": f"Deny #{short}"},  # <= 24 characters
        "submit": {"type": "plain_text", "text": "Deny"},
        "private_metadata": short,
        "blocks": [
            {
                "type": "input",
                "block_id": "reason",
                "label": {"type": "plain_text", "text": "Why is this denied? The author reads it."},
                "element": {
                    "type": "plain_text_input",
                    "action_id": "reason",
                    "multiline": True,
                    "max_length": 1000,
                },
            }
        ],
    }


def _receipt_view(text: str, title: str = "Denied") -> dict[str, Any]:
    """The modal as the request returns it: one section, nothing left to submit."""
    return {
        "type": "modal",
        "title": {"type": "plain_text", "text": title},
        "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": text[:2900]}}],
    }


async def _slack_action(db: AsyncSession, payload: dict[str, Any]) -> dict[str, Any]:
    """A button click: resolve the clicker, decide through the shared path, replace the message with the receipt."""
    if payload.get("type") != "block_actions":
        return {"ignored": True}
    verb, _, short = str(payload["actions"][0]["action_id"]).partition(":")
    if verb not in ("approve", "reject"):
        return {"ignored": True}
    client = SlackClient(settings.slack_bot_token)
    url = payload["response_url"]
    if verb == "reject":
        # Deny needs a reason (as Telegram /reject does). The trigger_id lives
        # three seconds: open the form first, resolve who clicked at submission.
        try:
            await client.open_view(payload["trigger_id"], _deny_view(short))
        except SlackError as exc:  # expired trigger, blocked modal: say so, never 5xx
            logger.warning("Slack deny form for #%s failed to open: %s", short, exc)
            await client.respond(
                url, {"response_type": "ephemeral", "text": _DENY_FORM_FAILED}
            )
        return {"status": "deny_form_opened"}
    member = await _member_for_slack_user(db, client, payload["user"]["id"])
    if member is None:
        await client.respond(url, {"response_type": "ephemeral", "text": _TEAM_PAGE_HINT})
        return {"status": "unknown_member"}
    # One decide path for every transport: same lookup, apply_decision and
    # live-update event as Telegram /approve.
    reply = await decide_from_chat(db, f"/{verb} #{short}", f"/{verb}", member.name)
    # Slack's chat.update refuses ephemeral messages; response_url is the documented way.
    await client.respond(
        url,
        {"replace_original": True, "response_type": "ephemeral", "text": f"{reply}\n{_SLACK_RECEIPT_FOOTER}"},
    )
    return {"status": "handled"}


async def _slack_view(db: AsyncSession, payload: dict[str, Any]) -> dict[str, Any]:
    """A submitted modal: the deny form → the shared decide path; the modal becomes the receipt.

    Answered in the HTTP response (three seconds, ``response_action: update``) —
    a ``view_submission`` carries no ``response_url``.
    """
    view = payload.get("view") or {}
    if view.get("callback_id") != "deny":
        return {"ignored": True}
    short = str(view.get("private_metadata") or "")
    values = (view.get("state") or {}).get("values") or {}
    reason = str(((values.get("reason") or {}).get("reason") or {}).get("value") or "").strip()

    def not_denied(text: str) -> dict[str, Any]:
        return {"response_action": "update", "view": _receipt_view(text, "Not denied")}

    # private_metadata came back from the client: a forged id must not reach the lookup.
    if not re.fullmatch(r"[0-9a-f]{4,32}", short) or not reason:
        return not_denied(_DECISION_USAGE["/reject"])
    client = SlackClient(settings.slack_bot_token)
    member = await _member_for_slack_user(db, client, payload["user"]["id"])
    if member is None:
        return not_denied(_TEAM_PAGE_HINT)
    reply = await decide_from_chat(db, f"/reject #{short} {reason}", "/reject", member.name)
    return {"response_action": "update", "view": _receipt_view(f"{reply}\n{_SLACK_RECEIPT_FOOTER}")}


async def _say(client: SlackClient, channel: str, text: str) -> None:
    """Post a reply in a DM; a refused send must not 5xx — Slack would redeliver and record the answer twice."""
    try:
        await client.post_message(channel, text)
    except SlackError as exc:
        logger.warning("Slack reply to %s failed: %s", channel, exc)


async def _slack_event(db: AsyncSession, event: dict[str, Any]) -> dict[str, Any]:
    """A DM to the bot is a standup answer — the same ``record_answer`` path as Telegram plain text.

    The convo is already armed under the member's email
    (``StandupService.start_round``): the key everyone without a Telegram link replies on.
    """
    if event.get("type") != "message" or event.get("channel_type") != "im":
        return {"ignored": True}
    if event.get("bot_id") or event.get("subtype"):  # our own DMs, edits, joins
        return {"ignored": True}
    text = str(event.get("text") or "").strip()
    if not text or text.startswith("/"):
        return {"ignored": True}
    client = SlackClient(settings.slack_bot_token)
    member = await _member_for_slack_user(db, client, event["user"])
    if member is None:
        await _say(client, event["channel"], _TEAM_PAGE_HINT)
        return {"status": "unknown_member"}
    result = await StandupService(db).record_answer(member.email, text)
    if result.reply:
        await _say(client, event["channel"], result.reply)
    if result.round_complete and result.round_id:
        close_standup_round.delay(result.round_id)
    return {"status": "handled"}


@router.post("/slack")
async def slack_webhook(request: Request, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    """Signed Slack request → the decision queue with Approve / Deny buttons, a read
    command, /skip / /ask / /reset, one of those clicks, a submitted reason form,
    or a standup answer.

    Identity is the caller's email via ``users.info``, matched like the Webex
    route. ``SLACK_LIVE`` stays the one switch: the handshake passes, and until
    it is true nothing else is read or decided.
    """
    if not (settings.slack_bot_token and settings.slack_signing_secret):
        raise HTTPException(503, "Slack inbound not configured (SLACK_BOT_TOKEN + SLACK_SIGNING_SECRET)")
    body = await request.body()
    timestamp = request.headers.get("X-Slack-Request-Timestamp", "")
    if not timestamp.isdigit() or abs(time.time() - int(timestamp)) > _SLACK_MAX_SKEW:
        raise HTTPException(401, "Stale or missing timestamp")
    # Compare bytes: a non-ASCII header would make compare_digest raise on str.
    if not hmac.compare_digest(
        request.headers.get("X-Slack-Signature", "").encode(),
        slack_signature(settings.slack_signing_secret, timestamp, body).encode(),
    ):
        raise HTTPException(401, "Bad signature")
    is_json = "application/json" in request.headers.get("content-type", "")
    payload: dict[str, Any] = json.loads(body) if is_json else {}
    if payload.get("type") == "url_verification":  # Slack's handshake when the URL is saved
        return {"challenge": payload["challenge"]}
    if not settings.slack_live:  # fail-closed like every Slack send
        return {"response_type": "ephemeral", "text": _SLACK_NOT_LIVE}
    if is_json:
        if payload.get("type") == "event_callback":
            return await _slack_event(db, payload.get("event") or {})
        return {"ignored": True}
    form = urllib.parse.parse_qs(body.decode())
    if "payload" in form:
        payload = json.loads(form["payload"][0])
        if payload.get("type") == "view_submission":  # a modal was submitted
            return await _slack_view(db, payload)
        return await _slack_action(db, payload)
    return await _slack_command(db, form)
