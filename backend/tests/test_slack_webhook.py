"""Pure tests for the Slack inbound webhook (issue #120): no network, no DB.

TestClient drives the real middleware stack (passcode gate included);
``get_db`` is swapped for the one-query fake (the member lookup), ``SlackClient``
for a recorder and ``decide_from_chat`` / ``decision_items`` / ``run_command`` for
recorders — so "handled" means "the same /approve text went down the shared decide
path and the receipt went to the response_url", never "the network answered".
Requests are signed exactly as Slack signs (and as the route recomputes).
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
from app.integrations.commands import READ_COMMANDS
from app.integrations.slack_client import SlackError
from app.main import app
from app.models.team import TeamMember
from app.services.ask_service import ASK_USAGE, RESET_REPLY
from app.services.brief_service import BriefService
from app.services.standup_service import AnswerResult, StandupService
from app.services.team_service import TeamService

SECRET, SARAH, HOOK = "slack-sec", "sarah@northwind.dev", "https://hooks.slack.com/actions/A1/2/xyz"
TEAM_PAGE_HINT = "No team member with that email — add it on the Team page."
FOOTER = "_Run /decisions again for the rest of the queue._"
OUT_LINE = "You're marked out for today's standup — no more nudges 🏖"


class _Redis:
    """Just enough async Redis for /reset: the delete and the close, recorded."""

    def __init__(self):
        self.deleted, self.closed = [], 0

    async def delete(self, key):
        self.deleted.append(key)

    async def aclose(self):
        self.closed += 1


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
        posted=[],
        closed=[],
        decided=[],
        opened=[],
        open_error=None,
        reads=0,
        ran=[],
        items=[],
        skips=[],
        asked=[],
        redis=_Redis(),
        db=_DB(TeamMember(name="Sarah Chen", email=SARAH)),
    )

    class FakeSlack:
        def __init__(self, token):
            pass

        async def get_email(self, user_id):
            box.looked_up.append(user_id)
            return box.emails.get(user_id, "")

        async def open_view(self, trigger_id, view):
            if box.open_error is not None:
                raise box.open_error
            box.opened.append((trigger_id, view))

        async def respond(self, response_url, payload):
            box.responded.append((response_url, payload))

        async def post_message(self, channel, text):
            box.posted.append((channel, text))

    box.client_cls = FakeSlack

    async def _decide(session, text, command, reviewer):
        box.decided.append((text, command, reviewer))
        return f"REPLY to {text}"

    async def _items(session):
        box.reads += 1
        return box.items

    monkeypatch.setattr(webhooks, "SlackClient", FakeSlack)
    monkeypatch.setattr(webhooks, "decide_from_chat", _decide)
    monkeypatch.setattr(webhooks, "decision_items", _items)
    monkeypatch.setattr(webhooks, "close_standup_round", SimpleNamespace(delay=box.closed.append))
    # .delay takes the three task args: a lambda, not list.append
    monkeypatch.setattr(
        webhooks, "answer_slack_ask", SimpleNamespace(delay=lambda *args: box.asked.append(args))
    )
    monkeypatch.setattr(webhooks.standup_state, "get_redis", lambda: box.redis)
    app.dependency_overrides[get_db] = _override(box.db)
    try:
        yield box
    finally:
        app.dependency_overrides.clear()


def _patch_run(monkeypatch, box):
    """run_command -> a recorder (the real one needs the DB)."""
    async def _run(session, command, *, brief_text=None):
        box.ran.append((command, brief_text))
        return f"REPLY {command}"

    monkeypatch.setattr(webhooks, "run_command", _run)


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


def _event(**over):  # a DM to the bot: the message.im event Slack delivers
    event = {
        "type": "message",
        "user": "U1",
        "text": "Shipped the retry job",
        "ts": "1700000001.000200",
        "channel": "D1",
        "channel_type": "im",
        **over,
    }
    return _json({"type": "event_callback", "event": event})


def _record(monkeypatch, results):
    """StandupService.record_answer -> a recorder returning the queued AnswerResults."""
    calls, results = [], list(results)

    async def _answer(self, key, text):
        calls.append((key, text))
        return results.pop(0)

    monkeypatch.setattr(StandupService, "record_answer", _answer)
    return calls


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
        "trigger_id": "TRIGGER1",
        "actions": [{"action_id": action_id, "block_id": "x", "type": "button"}],
    }


def _view(short="00000001", reason="Scope is wrong", *, callback="deny"):
    """A submitted modal: the ``view_submission`` shape Slack documents."""
    return _action(
        {
            "type": "view_submission",
            "user": {"id": "U1"},
            "view": {
                "callback_id": callback,
                "private_metadata": short,
                "state": {"values": {"reason": {"reason": {"type": "plain_text_input", "value": reason}}}},
            },
        }
    )


def _receipt(r):
    """A modal receipt: answered in the HTTP response → ``(title, text)``."""
    body = r.json()
    assert body["response_action"] == "update"
    view = body["view"]
    assert view["type"] == "modal" and "submit" not in view  # nothing left to submit
    [text] = [b["text"]["text"] for b in view["blocks"]]
    return view["title"]["text"], text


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


# --- Read commands over Slack (issue #125) ---


def test_a_read_is_answered_through_the_shared_module(slack, monkeypatch):
    _patch_run(monkeypatch, slack)
    r = _command(command="/blockers")
    assert r.status_code == 200
    assert r.json() == {"response_type": "ephemeral", "text": "REPLY /blockers"}  # no blocks
    assert slack.ran == [("/blockers", BriefService.to_slack_text)]
    assert slack.reads == 0  # the queue was not read


@pytest.mark.parametrize("read", sorted(READ_COMMANDS - {"/decisions"}))
def test_every_read_routes(slack, monkeypatch, read):
    _patch_run(monkeypatch, slack)
    assert _command(command=read).json()["text"] == f"REPLY {read}"
    assert slack.ran[0][0] == read


def test_one_command_fronts_the_reads(slack, monkeypatch):
    _patch_run(monkeypatch, slack)
    body = _command(command="/da", text="blockers").json()
    assert body == {"response_type": "ephemeral", "text": "REPLY /blockers"}
    assert slack.ran == [("/blockers", BriefService.to_slack_text)]
    slack.ran.clear()
    slack.items = [_item(1)]
    body = _command(command="/da", text="decisions").json()
    assert [e["action_id"] for e in _buttons(body)] == ["approve:00000001", "reject:00000001"]
    body = _command(command="/da", text="help").json()
    assert body == {"response_type": "ephemeral", "text": webhooks._SLACK_HELP}
    assert slack.ran == []  # the queue and the help never reach run_command


def test_help_lists_only_what_slack_answers(slack):  # the real run_command
    lines = _command(command="/help").json()["text"].splitlines()
    assert lines[0] == "Commands:"
    for read in sorted(READ_COMMANDS):  # the nine reads stay
        assert any(line.startswith(f"{read} ") for line in lines), read
    for telegram_only in ("/start", "/approve", "/reject"):  # linking and typed decisions
        assert not any(line.startswith(telegram_only) for line in lines), telegram_only
    for twin in ("/skip", "/off", "/ask", "/reset"):  # the Slack twins, sequel to #125
        assert any(line.startswith(twin) for line in lines), twin
    assert lines[-1] == "Anything else (plain text) is your standup answer."  # true in a DM (#119)


def test_an_unknown_command_says_so(slack):  # the real run_command, before any DB access
    body = _command(command="/da").json()  # no text
    assert body == {
        "response_type": "ephemeral",
        "text": "Unknown command /da. Send /help to see what I understand.",
    }


def test_the_identity_gate_comes_before_the_read(slack, monkeypatch):
    _patch_run(monkeypatch, slack)
    body = _command(command="/blockers", user_id="U9").json()
    assert body == {"response_type": "ephemeral", "text": TEAM_PAGE_HINT}
    assert slack.ran == []


@pytest.mark.parametrize(
    ("form", "expected"),
    [
        ({"command": ["/blockers"]}, ("/blockers", "")),
        ({"command": ["/da"], "text": ["decisions extra"]}, ("/decisions", "extra")),
        ({"command": ["/da"], "text": ["nope"]}, ("/da", "nope")),
        ({"command": ["/da"], "text": [""]}, ("/da", "")),
        ({}, ("", "")),
        ({"command": ["/decisions"], "text": ["status"]}, ("/decisions", "status")),  # a per-read command wins
        ({"command": ["/skip"], "text": ["out sick"]}, ("/skip", "out sick")),
        ({"command": ["/da"], "text": ["ask what slipped?"]}, ("/ask", "what slipped?")),
    ],
)
def test_slack_command_name_on_the_raw_shapes(form, expected):
    assert webhooks._slack_command_name(form) == expected


# --- /skip, /ask and /reset over Slack (sequel to #125) ---


def _patch_skip(monkeypatch, box):
    """StandupService.mark_member_skipped -> a recorder (the real one needs the DB)."""
    async def _skip(self, member, reason):
        box.skips.append((member, reason))
        return OUT_LINE

    monkeypatch.setattr(StandupService, "mark_member_skipped", _skip)


def test_skip_marks_the_caller_out_by_member(slack, monkeypatch):
    _patch_skip(monkeypatch, slack)
    expected = {"response_type": "ephemeral", "text": OUT_LINE}
    assert _command(command="/skip", text="out sick").json() == expected
    assert _command(command="/da", text="skip").json() == expected  # one command fronting it all
    assert slack.skips == [(slack.db.member, "out sick"), (slack.db.member, "")]  # bare = default reason


OFF_LINE = "🗓️ Time off recorded: Thu 17 Dec — sick."


def test_off_records_the_callers_time_off(slack, monkeypatch):
    offs = []

    async def _off(self, member, args):
        offs.append((member, args))
        return OFF_LINE

    monkeypatch.setattr(TeamService, "record_time_off", _off)
    expected = {"response_type": "ephemeral", "text": OFF_LINE}
    assert _command(command="/off", text="tomorrow sick").json() == expected
    assert _command(command="/da", text="off tomorrow sick").json() == expected  # the fronting form
    assert offs == [(slack.db.member, "tomorrow sick")] * 2


def test_ask_is_answered_off_the_request(slack):
    holding = {"response_type": "ephemeral", "text": webhooks._ASK_HOLDING}
    assert _command(command="/ask", text="what slipped?").json() == holding
    assert _command(command="/da", text="ask what slipped?").json() == holding
    assert slack.asked == [(HOOK, "U1", "what slipped?")] * 2  # the worker answers via response_url
    assert _command(command="/ask").json() == {"response_type": "ephemeral", "text": ASK_USAGE}
    assert len(slack.asked) == 2  # no question, nothing dispatched


def test_reset_clears_the_ask_memory(slack):
    assert _command(command="/reset").json() == {"response_type": "ephemeral", "text": RESET_REPLY}
    assert slack.redis.deleted == ["telegram:ask:U1"] and slack.redis.closed == 1  # the full key


def test_the_identity_gate_comes_before_skip_ask_and_reset(slack, monkeypatch):
    _patch_skip(monkeypatch, slack)
    hint = {"response_type": "ephemeral", "text": TEAM_PAGE_HINT}
    for form in ({"command": "/skip"}, {"command": "/ask", "text": "q"}, {"command": "/reset"}):
        assert _command(user_id="U9", **form).json() == hint, form
    assert slack.skips == [] and slack.asked == [] and slack.redis.deleted == []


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


def test_deny_button_opens_the_reason_form_instead_of_deciding_blind(slack):
    r = _action(_click("reject:00000001"))
    assert r.status_code == 200 and r.json() == {"status": "deny_form_opened"}
    # the trigger_id lives three seconds: the form opens before any lookup or decision
    assert slack.decided == [] and slack.responded == [] and slack.looked_up == []
    [(trigger_id, view)] = slack.opened
    assert trigger_id == "TRIGGER1"
    assert view["callback_id"] == "deny" and view["private_metadata"] == "00000001"
    assert len(view["title"]["text"]) <= 24  # Slack's modal title limit
    [block] = [b for b in view["blocks"] if b["type"] == "input" and b["block_id"] == "reason"]
    assert block["element"]["multiline"] is True and not block.get("optional")  # a reason is required


def test_a_submitted_reason_runs_the_shared_decide_path(slack):
    title, text = _receipt(_view())
    assert slack.decided == [("/reject #00000001 Scope is wrong", "/reject", "Sarah Chen")]
    assert title == "Denied"
    assert text.startswith("REPLY to /reject #00000001 Scope is wrong") and text.endswith(FOOTER)
    assert slack.responded == [] and slack.opened == []  # a submission carries no response_url


def test_a_submission_by_an_unknown_email_decides_nothing(slack):
    slack.db.member = None
    assert _receipt(_view()) == ("Not denied", TEAM_PAGE_HINT)
    assert slack.decided == []


def test_a_forged_id_never_reaches_the_lookup(slack):
    assert _receipt(_view("zzzz-not-an-id")) == ("Not denied", "Usage: /reject <id> <reason>")
    assert slack.decided == [] and slack.looked_up == []


def test_an_empty_reason_is_the_usage_line(slack):
    assert _receipt(_view(reason="   ")) == ("Not denied", "Usage: /reject <id> <reason>")
    assert slack.decided == [] and slack.looked_up == []


def test_a_refused_form_still_answers_200(slack):
    slack.open_error = SlackError(500, "expired_trigger_id")
    r = _action(_click("reject:00000001"))
    assert r.status_code == 200 and r.json() == {"status": "deny_form_opened"}
    assert slack.responded == [(HOOK, {"response_type": "ephemeral", "text": webhooks._DENY_FORM_FAILED})]
    assert slack.decided == []  # a 5xx would make Slack retry the click


def test_other_views_are_ignored(slack):
    assert _view(callback="mystery").json() == {"ignored": True}
    assert slack.looked_up == [] and slack.decided == []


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


# --- Events API: a DM to the bot is a standup answer (issue #119) ---

def test_dm_answer_records_under_the_email_and_asks_the_next_question(slack, monkeypatch):
    next_q = "What are you working on **today**?"
    calls = _record(monkeypatch, [AnswerResult(reply=next_q, round_id="r1")])
    r = _event()
    assert r.status_code == 200 and r.json() == {"status": "handled"}
    assert calls == [(SARAH, "Shipped the retry job")]  # the email key start_round arms
    assert slack.posted == [("D1", next_q)] and slack.closed == []


def test_last_answer_closes_the_round(slack, monkeypatch):
    thanks = "✅ Thanks, your standup is recorded!"
    _record(
        monkeypatch,
        [AnswerResult(reply=thanks, entry_completed=True, round_id="r1", round_complete=True)],
    )
    _event()
    assert slack.posted == [("D1", thanks)] and slack.closed == ["r1"]


def test_answer_with_no_reply_sends_nothing(slack, monkeypatch):
    calls = _record(monkeypatch, [AnswerResult(reply=None)])
    assert _event(text="  Shipped the retry job  ").json() == {"status": "handled"}
    assert calls == [(SARAH, "Shipped the retry job")]  # stripped, like handle_update
    assert slack.posted == [] and slack.closed == []


def test_dm_without_an_active_standup_gets_the_no_standup_line(slack, monkeypatch):
    line = "There's no active standup for you right now. 🙂"
    _record(monkeypatch, [AnswerResult(reply=line)])
    _event(text="hello?")
    assert slack.posted == [("D1", line)] and slack.closed == []


def test_non_answer_events_are_ignored_before_any_lookup(slack, monkeypatch):
    async def _boom(self, key, text):
        raise AssertionError(f"should not record: {key} {text}")

    monkeypatch.setattr(StandupService, "record_answer", _boom)
    for over in (
        {"bot_id": "B1"},  # our own question re-fires the event
        {"subtype": "message_changed"},
        {"channel_type": "channel"},
        {"text": "/decisions"},  # a typed command is not an answer
        {"text": "   "},
    ):
        assert _event(**over).json() == {"ignored": True}, over
    assert slack.looked_up == [] and slack.posted == [] and slack.closed == []


def test_dm_from_an_unknown_email_gets_the_team_page_hint(slack, monkeypatch):
    calls = _record(monkeypatch, [])
    slack.db.member = None
    assert _event().json() == {"status": "unknown_member"}
    assert slack.posted == [("D1", TEAM_PAGE_HINT)] and calls == []


def test_answer_is_keyed_by_the_stored_email_not_slacks_casing(slack, monkeypatch):
    calls = _record(monkeypatch, [AnswerResult(reply=None)])
    slack.emails["U1"] = "Sarah@Northwind.dev"
    _event()
    assert calls == [(SARAH, "Shipped the retry job")]


def test_a_refused_reply_still_answers_200(slack, monkeypatch):
    calls = _record(monkeypatch, [AnswerResult(reply="What are you working on **today**?")])

    async def _refused(self, channel, text):
        raise SlackError(500, "boom")

    monkeypatch.setattr(slack.client_cls, "post_message", _refused)
    r = _event()
    assert r.status_code == 200 and r.json() == {"status": "handled"}
    assert len(calls) == 1  # a 5xx would make Slack redeliver and record the answer twice


def test_dm_answer_is_not_read_when_not_live(slack, monkeypatch):
    calls = _record(monkeypatch, [])
    monkeypatch.setattr(settings, "slack_live", False)
    notice = {"response_type": "ephemeral", "text": webhooks._SLACK_NOT_LIVE}
    assert _event().json() == notice
    assert calls == [] and slack.looked_up == [] and slack.posted == []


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
    # Inside the window, with a second of slack: the request's own latency eats into 299.
    assert _command(ts=str(int(time.time()) - 298)).status_code == 200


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
    assert _command(command="/ask", text="q").json() == notice  # no LLM spend while not live
    assert _action(_click("approve:00000001")).json() == notice
    assert slack.looked_up == [] and slack.reads == 0 and slack.decided == []
    assert slack.asked == [] and slack.responded == []


def test_unconfigured_is_503(slack, monkeypatch):
    for key in ("slack_bot_token", "slack_signing_secret"):
        with monkeypatch.context() as m:  # one setting off at a time, restored after
            m.setattr(settings, key, "")
            assert _command().status_code == 503, key
    assert slack.looked_up == []


def test_webhook_bypasses_the_passcode_gate(slack, monkeypatch):
    monkeypatch.setattr(settings, "passcode", "sesame")
    assert _command().status_code == 200
