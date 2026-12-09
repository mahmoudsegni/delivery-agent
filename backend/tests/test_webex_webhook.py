"""Pure tests for the Webex inbound webhook (issue #112): no network, no DB.

TestClient drives the real middleware stack (passcode gate included);
``get_db`` is swapped for a one-query fake (the member lookup), ``WebexClient``
for a recorder and ``run_command`` for a recorder — so "handled" means "the
right text went to the right room", never "the network answered". The
signature is computed here exactly as the route computes it.
"""

import hashlib
import hmac
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.dialects import postgresql

from app.api.v1 import webhooks
from app.config import settings
from app.database import get_db
from app.integrations import commands, webex_client
from app.integrations.webex_client import WebexClient
from app.main import app
from app.models.team import TeamMember

SECRET = "spark-sec"
MSG_ID = "Y2lzY29zcGFyazovL3VzL01FU1NBR0Uvabc"
ROOM = "Y2lzY29zcGFyazovL3VzL1JPT00vabc"
SARAH = "sarah@northwind.dev"
BOT = "bot@webex.bot"
TEAM_PAGE_HINT = "No team member with that email — add it on the Team page."


class _Result:
    def __init__(self, row):
        self.row = row

    def scalar_one_or_none(self):
        return self.row


class _DB:
    """AsyncSession stand-in: one query (the member lookup), recorded."""

    def __init__(self, member):
        self.member = member
        self.stmt = None

    async def execute(self, stmt):
        self.stmt = stmt
        return _Result(self.member)


def _override(db):
    async def _gen():
        yield db

    return _gen


@pytest.fixture()
def webex(monkeypatch):
    """Inbound configured, fake Webex + fake DB; ``_post(webex, ...)`` drives the route."""
    for key, value in {
        "webex_bot_token": "tok",
        "webex_webhook_secret": SECRET,
        "app_public_url": "http://192.168.1.20:3002",
        "webex_bot_email": BOT,
    }.items():
        monkeypatch.setattr(settings, key, value)
    box = SimpleNamespace(
        msg={"roomId": ROOM, "personEmail": SARAH, "text": "/help"},
        fetched=[],
        sent=[],
        ran=[],
        db=_DB(TeamMember(name="Sarah Chen", email=SARAH)),
    )

    class FakeWebex:
        def __init__(self, token, base_url=None):
            pass

        async def get_message(self, message_id):
            box.fetched.append(message_id)
            return box.msg

        async def send_to_room(self, room_id, markdown):
            box.sent.append((room_id, markdown))
            return {}

    async def _run_command(db, text):
        box.ran.append(text)
        return f"REPLY to {text}"

    monkeypatch.setattr(webhooks, "WebexClient", FakeWebex)
    monkeypatch.setattr(webhooks, "run_command", _run_command)
    app.dependency_overrides[get_db] = _override(box.db)
    try:
        yield box
    finally:
        app.dependency_overrides.clear()


def _post(box, *, msg=None, secret=SECRET, sign=True, **event_over):
    payload = {"resource": "messages", "event": "created", "data": {"id": MSG_ID}, **event_over}
    body = json.dumps(payload).encode()
    headers = {}
    if sign:
        headers["X-Spark-Signature"] = hmac.new(secret.encode(), body, hashlib.sha1).hexdigest()
    box.msg = {**box.msg, **(msg or {})}
    return TestClient(app).post("/api/v1/webhooks/webex", content=body, headers=headers)


def test_signed_command_from_a_member_is_answered_in_its_room(webex):
    r = _post(webex, msg={"text": "  /status  ", "personEmail": "Sarah@Northwind.dev"})
    assert r.status_code == 200 and r.json() == {"status": "handled"}
    assert webex.fetched == [MSG_ID]  # re-read by id, never trusted from the payload
    assert webex.ran == ["/status"]  # stripped, handed to the shared runner
    assert webex.sent == [(ROOM, "REPLY to /status")]
    sql = str(
        webex.db.stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    )
    assert "lower(team_members.email) = 'sarah@northwind.dev'" in sql  # identity = email, case-insensitive


def test_help_is_the_real_help_text(webex, monkeypatch):
    monkeypatch.setattr(webhooks, "run_command", commands.run_command)  # /help touches no DB
    _post(webex)
    assert webex.sent == [(ROOM, commands._HELP_TEXT)]


def test_telegram_only_commands_get_the_unknown_line(webex, monkeypatch):
    monkeypatch.setattr(webhooks, "run_command", commands.run_command)
    _post(webex, msg={"text": "/approve a1b2c3d4"})
    assert webex.sent == [(ROOM, "Unknown command /approve. Send /help to see what I understand.")]


def test_unknown_email_gets_the_team_page_hint(webex):
    webex.db.member = None
    r = _post(webex)
    assert r.json() == {"status": "unknown_member"}
    assert webex.sent == [(ROOM, TEAM_PAGE_HINT)] and webex.ran == []


def test_self_message_is_ignored(webex):
    r = _post(webex, msg={"personEmail": BOT})
    assert r.json() == {"ignored": True}
    assert webex.sent == [] and webex.ran == [] and webex.db.stmt is None


def test_plain_text_is_ignored(webex):
    assert _post(webex, msg={"text": "shipped the retry job"}).json() == {"ignored": True}
    assert webex.sent == [] and webex.ran == []


def test_other_events_are_ignored_before_any_fetch(webex):
    assert _post(webex, resource="memberships").json() == {"ignored": True}
    assert _post(webex, event="deleted").json() == {"ignored": True}
    assert webex.fetched == []


def test_bad_or_missing_signature_is_401_before_any_fetch(webex):
    assert _post(webex, secret="other").status_code == 401
    assert _post(webex, sign=False).status_code == 401
    assert webex.fetched == [] and webex.sent == []


def test_non_ascii_signature_is_a_401_not_a_crash(webex):
    r = TestClient(app).post(
        "/api/v1/webhooks/webex",
        content=b"{}",
        # what a hostile client puts on the wire
        headers={"X-Spark-Signature": "é".encode("latin-1")},
    )
    assert r.status_code == 401


def test_unconfigured_is_503(webex, monkeypatch):
    for key in ("webex_bot_token", "webex_webhook_secret", "app_public_url"):
        with monkeypatch.context() as m:  # one setting off at a time, restored after
            m.setattr(settings, key, "")
            assert _post(webex).status_code == 503, key
    assert webex.fetched == []


def test_webhook_bypasses_the_passcode_gate(webex, monkeypatch):
    monkeypatch.setattr(settings, "passcode", "sesame")
    assert _post(webex).status_code == 200


async def test_get_message_is_a_bearer_get_without_the_live_gate(monkeypatch):
    monkeypatch.setattr(settings, "webex_live", False)
    monkeypatch.setattr(settings, "webex_redirect_to", "")
    calls = []

    class _Resp:
        status_code = 200

        def json(self):
            return {"id": MSG_ID, "text": "/help"}

    class _AsyncClient:
        def __init__(self, timeout):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, headers):
            calls.append((url, headers))
            return _Resp()

    monkeypatch.setattr(webex_client.httpx, "AsyncClient", _AsyncClient)
    assert (await WebexClient("tok").get_message(MSG_ID))["text"] == "/help"
    (url, headers), = calls
    assert url == f"https://webexapis.com/v1/messages/{MSG_ID}"
    assert headers == {"Authorization": "Bearer tok"}
