"""Pure tests for the Slack inbound webhook (issue #120): no network, no DB.

TestClient drives the real middleware stack (passcode gate included);
``get_db`` is swapped for the one-query fake (the member lookup), ``SlackClient``
for a recorder and ``decide_from_chat`` / ``decision_items`` for recorders — so
"handled" means "the same /approve text went down the shared decide path and
the receipt went to the response_url", never "the network answered". Requests
are signed exactly as Slack signs (and as the route recomputes).
"""

import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.dialects import postgresql

from app.api.v1 import webhooks
from app.api.v1.exec import DecisionItem
from app.config import settings
from app.database import get_db
from app.main import app
from app.models.team import TeamMember

SECRET, SARAH, HOOK = "slack-sec", "sarah@northwind.dev", "https://hooks.slack.com/actions/A1/2/xyz"
TEAM_PAGE_HINT = "No team member with that email — add it on the Team page."
FOOTER = "_Run /decisions again for the rest of the queue._"

# Slack's own worked example, typed byte for byte from
# docs.slack.dev/authentication/verifying-requests-from-slack (signing secret
# 8f742231b10e8888abcd99yyyzzz85a5, timestamp 1531420618).
DOCS_BODY = (
    b"token=xyzz0WbapA4vBCDEFasx0q6G&team_id=T1DC2JH3J&team_domain=testteamnow&channel_id=G8PSS9T3V"
    b"&channel_name=foobar&user_id=U2CERLKJA&user_name=roadrunner&command=%2Fwebhook-collect&text="
    b"&response_url=https%3A%2F%2Fhooks.slack.com%2Fcommands%2FT1DC2JH3J%2F397700885554%2F96rGlfmibIGlgcZRskXaIFfN"
    b"&trigger_id=398738663015.47445629121.803a0bc887a14d10d2c447fce8b6703c"
)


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
def slack(monkeypatch):
    """Inbound configured and live; fake Slack + fake DB; ``_command`` / ``_action`` drive the route."""
    for key, value in {
        "slack_bot_token": "xoxb-test",
        "slack_signing_secret": SECRET,
        "slack_live": True,
    }.items():
        monkeypatch.setattr(settings, key, value)
    box = SimpleNamespace(
        emails={"U1": SARAH},
        looked_up=[],
        responded=[],
        decided=[],
        reads=0,
        items=[],
        db=_DB(TeamMember(name="Sarah Chen", email=SARAH)),
    )

    class FakeSlack:
        def __init__(self, token):
            pass

        async def get_email(self, user_id):
            box.looked_up.append(user_id)
            return box.emails.get(user_id, "")

        async def respond(self, response_url, payload):
            box.responded.append((response_url, payload))

    async def _decide(session, text, command, reviewer):
        box.decided.append((text, command, reviewer))
        return f"REPLY to {text}"

    async def _items(session):
        box.reads += 1
        return box.items

    monkeypatch.setattr(webhooks, "SlackClient", FakeSlack)
    monkeypatch.setattr(webhooks, "decide_from_chat", _decide)
    monkeypatch.setattr(webhooks, "decision_items", _items)
    app.dependency_overrides[get_db] = _override(box.db)
    try:
        yield box
    finally:
        app.dependency_overrides.clear()


def _signed(body, *, ts=None, secret=SECRET, content_type):
    ts = str(int(time.time())) if ts is None else ts
    return TestClient(app).post(
        "/api/v1/webhooks/slack",
        content=body,
        headers={
            "content-type": content_type,
            "X-Slack-Request-Timestamp": ts,
            "X-Slack-Signature": webhooks.slack_signature(secret, ts, body),
        },
    )


def _command(*, ts=None, secret=SECRET, **fields):  # a slash command: the form Slack documents
    form = {
        "token": "t",
        "team_id": "T1",
        "channel_id": "D1",
        "user_id": "U1",
        "command": "/decisions",
        "text": "",
        "response_url": HOOK,
        **fields,
    }
    return _signed(
        urlencode(form).encode(), ts=ts, secret=secret, content_type="application/x-www-form-urlencoded"
    )


def _action(payload):  # a button click: form with payload=<json>
    return _signed(
        urlencode({"payload": json.dumps(payload)}).encode(),
        content_type="application/x-www-form-urlencoded",
    )


def _json(payload):
    return _signed(json.dumps(payload).encode(), content_type="application/json")


def _item(i, *, state="pending_review", type="coding_pr", escalated=False, hours=3) -> DecisionItem:
    return DecisionItem(
        id=f"{i:08x}-1234-4abc-8def-0123456789ab",
        type=type,
        state=state,
        scope="project",
        escalated=escalated,
        summary=f"Review the AI pull request for 'Task {i}'",
        created_at=datetime.now(timezone.utc) - timedelta(hours=hours),
    )


def _click(action_id, user="U1"):  # the block_actions fields the route reads
    return {
        "type": "block_actions",
        "user": {"id": user},
        "channel": {"id": "D1"},
        "message": {"ts": "1700000000.000100"},
        "response_url": HOOK,
        "actions": [{"action_id": action_id, "block_id": "x", "type": "button"}],
    }


def _buttons(body):
    return [e for b in body["blocks"] if b["type"] == "actions" for e in b["elements"]]


def test_signature_matches_slacks_published_example():
    assert webhooks.slack_signature("8f742231b10e8888abcd99yyyzzz85a5", "1531420618", DOCS_BODY) == (
        "v0=a2114d57b48eac39b9ad189dd8316235a7b4a8d21a10bd27519666489c69b503"
    )


def test_handshake_passes_even_when_not_live(slack, monkeypatch):
    monkeypatch.setattr(settings, "slack_live", False)
    challenge = "3eZbrw1aBm2pZGH0HK95dTr2M9RyqH3D"
    r = _json({"type": "url_verification", "challenge": challenge})
    assert r.status_code == 200 and r.json() == {"challenge": challenge}
    assert slack.looked_up == []


def test_slash_command_answers_the_queue_with_buttons(slack):
    slack.items = [
        _item(1),
        _item(2, state="approved"),
        _item(3, escalated=True, type="stale_blocker", hours=48),
    ]
    body = _command().json()
    assert body["response_type"] == "ephemeral"
    expected = [
        "📥 2 waiting on you",
        "PR Review the AI pull request for 'Task 1' · 3h #00000001",
        "PR Review the AI pull request for 'Task 2' · 3h",  # an approved PR keeps its age, loses the #id
        "⚠️ Stuck Review the AI pull request for 'Task 3' · 2d #00000003",
    ]
    assert [b["text"]["text"] for b in body["blocks"] if b["type"] == "section"] == expected
    assert body["text"].split("\n") == expected  # the no-blocks fallback is the same queue
    assert [e["action_id"] for e in _buttons(body)] == [
        "approve:00000001",
        "reject:00000001",
        "approve:00000003",
        "reject:00000003",
    ]
    assert [(e["text"]["text"], e["style"]) for e in _buttons(body)] == [
        ("Approve", "primary"),
        ("Deny", "danger"),
    ] * 2
    assert "00000002" not in json.dumps(_buttons(body))  # an approved PR has nothing to click
    assert slack.looked_up == ["U1"] and slack.reads == 1  # one users.info, one queue read


def test_empty_queue(slack):
    body = _command().json()
    assert body["text"] == "Nothing waiting on you 🎉"
    assert [b["type"] for b in body["blocks"]] == ["section"]


def test_queue_caps_at_eight_rows_of_buttons(slack):
    slack.items = [_item(i) for i in range(10)]
    body = _command().json()
    action_ids = [e["action_id"] for e in _buttons(body)]
    assert len(action_ids) == 16 and not any("00000008" in a for a in action_ids)
    assert body["text"].split("\n")[-1] == "+2 more"
    assert len(body["blocks"]) == 18  # header + 8 × (row, buttons) + the more-line: under Slack's 50


def test_unknown_email_gets_the_team_page_hint(slack):
    slack.db.member = None
    assert _command().json() == {"response_type": "ephemeral", "text": TEAM_PAGE_HINT}
    assert slack.reads == 0


def test_identity_is_a_case_insensitive_email_match(slack):
    slack.emails["U1"] = "Sarah@Northwind.dev"
    assert _command().status_code == 200
    sql = str(
        slack.db.stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    )
    assert "lower(team_members.email) = 'sarah@northwind.dev'" in sql


def test_approve_button_runs_the_shared_decide_path_and_replaces_the_message(slack):
    r = _action(_click("approve:00000001"))
    assert r.status_code == 200 and r.json() == {"status": "handled"}
    assert slack.decided == [("/approve #00000001", "/approve", "Sarah Chen")]
    assert slack.reads == 0  # a click decides; it never re-reads the queue
    assert slack.responded == [
        (
            HOOK,
            {
                "replace_original": True,
                "response_type": "ephemeral",
                "text": f"REPLY to /approve #00000001\n{FOOTER}",
            },
        )
    ]


def test_deny_button_records_from_slack_as_the_reason(slack):
    _action(_click("reject:00000001"))
    assert slack.decided == [("/reject #00000001 from Slack", "/reject", "Sarah Chen")]


def test_click_by_an_unknown_email_decides_nothing(slack):
    slack.db.member = None
    assert _action(_click("approve:00000001")).json() == {"status": "unknown_member"}
    assert slack.decided == []
    assert slack.responded == [(HOOK, {"response_type": "ephemeral", "text": TEAM_PAGE_HINT})]


def test_other_interactions_are_ignored_before_any_lookup(slack):
    assert _action({"type": "view_submission", "user": {"id": "U1"}}).json() == {"ignored": True}
    assert _action(_click("mystery:00000001")).json() == {"ignored": True}
    event = {"type": "event_callback", "event": {"type": "message", "user": "U1"}}
    assert _json(event).json() == {"ignored": True}
    assert slack.looked_up == [] and slack.decided == [] and slack.responded == []


def test_certificate_probe_is_acknowledged_only(slack):
    r = _signed(b"token=t&ssl_check=1", content_type="application/x-www-form-urlencoded")
    assert r.status_code == 200 and r.json() == {}
    assert slack.looked_up == []


def test_stale_or_bad_auth_is_401_before_anything_runs(slack):
    assert _command(ts=str(int(time.time()) - 301)).status_code == 401  # outside Slack's 5 minutes
    assert _command(ts="not-a-number").status_code == 401
    assert _command(secret="other").status_code == 401
    unsigned = TestClient(app).post(
        "/api/v1/webhooks/slack",
        content=b"",
        headers={"X-Slack-Request-Timestamp": str(int(time.time()))},  # a timestamp, no signature
    )
    assert unsigned.status_code == 401
    assert slack.looked_up == [] and slack.reads == 0 and slack.decided == []
    assert _command(ts=str(int(time.time()) - 299)).status_code == 200  # inside the window


def test_non_ascii_signature_is_a_401_not_a_crash(slack):
    r = TestClient(app).post(
        "/api/v1/webhooks/slack",
        content=b"",
        # what a hostile client puts on the wire
        headers={
            "X-Slack-Request-Timestamp": str(int(time.time())),
            "X-Slack-Signature": "é".encode("latin-1"),
        },
    )
    assert r.status_code == 401


def test_not_live_answers_the_notice_and_touches_nothing(slack, monkeypatch):
    monkeypatch.setattr(settings, "slack_live", False)
    notice = {"response_type": "ephemeral", "text": webhooks._SLACK_NOT_LIVE}
    assert _command().json() == notice
    assert _action(_click("approve:00000001")).json() == notice
    assert slack.looked_up == [] and slack.reads == 0 and slack.decided == []
    assert slack.responded == []


def test_unconfigured_is_503(slack, monkeypatch):
    for key in ("slack_bot_token", "slack_signing_secret"):
        with monkeypatch.context() as m:  # one setting off at a time, restored after
            m.setattr(settings, key, "")
            assert _command().status_code == 503, key
    assert slack.looked_up == []


def test_webhook_bypasses_the_passcode_gate(slack, monkeypatch):
    monkeypatch.setattr(settings, "passcode", "sesame")
    assert _command().status_code == 200
