"""Pure tests for the Webex inbound webhook (issue #112): no network, no DB.

TestClient drives the real middleware stack (passcode gate included);
``get_db`` is swapped for a one-query fake (the member lookup), ``WebexClient``
for a recorder and ``run_command`` for a recorder — so "handled" means "the
right text went to the right room", never "the network answered". The
signature is computed here exactly as the route computes it. The act commands
(``/approve`` … ``/reset``, #134) get recorders too, and the ``/ask`` task is
driven with a fake session / LLM / client / Redis like ``test_slack_ask``.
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
from app.integrations.webex_client import WebexClient, WebexError
from app.main import app
from app.models.team import TeamMember
from app.services.ask_service import ASK_USAGE, RESET_REPLY
from app.services.standup_service import AnswerResult
from app.tasks import standup_tasks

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


DECIDED = "✅ Approved #a1b2c3d4 — Ship the retry job"
SKIPPED = "Marked out of today's standup."
OFF_LINE = "🗓️ Time off recorded: Thu 17 Dec — sick."


@pytest.fixture()
def acts(webex, monkeypatch):
    """On top of ``webex``: the act commands' collaborators as recorders."""
    webex.decided, webex.skipped, webex.offs, webex.dispatched, webex.deleted = [], [], [], [], []
    webex.closed = 0
    webex.answered, webex.round_closed = [], []
    webex.answer = AnswerResult(reply=None)

    async def _decide(db, text, command, reviewer):
        webex.decided.append((db, text, command, reviewer))
        return DECIDED

    class FakeStandup:
        def __init__(self, db):
            pass

        async def mark_member_skipped(self, member, reason):
            webex.skipped.append((member, reason))
            return SKIPPED

        async def record_answer(self, key, text):
            webex.answered.append((key, text))
            return webex.answer

    class FakeTeam:
        def __init__(self, db):
            pass

        async def record_time_off(self, member, args):
            webex.offs.append((member, args))
            return OFF_LINE

    async def _delete(key):
        webex.deleted.append(key)

    async def _aclose():
        webex.closed += 1

    monkeypatch.setattr(webhooks, "decide_from_chat", _decide)
    monkeypatch.setattr(webhooks, "StandupService", FakeStandup)
    monkeypatch.setattr(webhooks, "TeamService", FakeTeam)
    monkeypatch.setattr(
        webhooks, "answer_webex_ask", SimpleNamespace(delay=lambda *a: webex.dispatched.append(a))
    )
    monkeypatch.setattr(
        webhooks,
        "close_standup_round",
        SimpleNamespace(delay=lambda *a: webex.round_closed.append(a)),
    )
    monkeypatch.setattr(
        webhooks.standup_state, "get_redis", lambda: SimpleNamespace(delete=_delete, aclose=_aclose)
    )
    return webex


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


def test_help_is_the_real_help_minus_start(webex):
    _post(webex)
    [(_, reply)] = webex.sent
    assert reply == "\n".join(
        line for line in commands._HELP_TEXT.splitlines() if not line.startswith("/start")
    )
    assert "/start" not in reply
    for kept in ("/approve", "/reject", "/skip", "/off", "/ask", "/reset", "/decisions"):
        assert any(line.startswith(kept) for line in reply.splitlines()), kept
    assert webex.ran == []  # answered before the read runner


def test_start_is_still_telegram_only(webex, monkeypatch):
    monkeypatch.setattr(webhooks, "run_command", commands.run_command)
    _post(webex, msg={"text": "/start 1234"})
    assert webex.sent == [(ROOM, "Unknown command /start. Send /help to see what I understand.")]


# --- the act commands (#134): everything Telegram and Slack could already do, typed in the room


def test_approve_and_reject_decide_through_the_shared_path(acts):
    for verb, tail in (("approve", "ship it"), ("reject", "no time")):
        text = f"/{verb} #a1b2c3d4 {tail}"
        assert _post(acts, msg={"text": text}).json() == {"status": "handled"}
        assert acts.sent[-1] == (ROOM, DECIDED)
    assert acts.decided == [
        (acts.db, "/approve #a1b2c3d4 ship it", "/approve", "Sarah Chen"),
        (acts.db, "/reject #a1b2c3d4 no time", "/reject", "Sarah Chen"),
    ]
    assert acts.ran == []  # never the read runner


def test_skip_marks_the_caller_out(acts):
    assert _post(acts, msg={"text": "/skip out sick"}).json() == {"status": "handled"}
    assert _post(acts, msg={"text": "/skip"}).json() == {"status": "handled"}
    assert acts.skipped == [(acts.db.member, "out sick"), (acts.db.member, "")]
    assert acts.sent == [(ROOM, SKIPPED), (ROOM, SKIPPED)]


def test_off_records_the_callers_time_off(acts):
    assert _post(acts, msg={"text": "/off tomorrow sick"}).json() == {"status": "handled"}
    assert acts.offs == [(acts.db.member, "tomorrow sick")]
    assert acts.sent == [(ROOM, OFF_LINE)] and acts.ran == []  # never the read runner


def test_ask_without_a_question_is_the_usage_line(acts):
    _post(acts, msg={"text": "/ask"})
    assert acts.sent == [(ROOM, ASK_USAGE)] and acts.dispatched == []


def test_ask_answers_a_holding_line_and_dispatches_the_answer(acts):
    assert _post(acts, msg={"text": "/ask what slipped?"}).json() == {"status": "handled"}
    assert acts.sent == [(ROOM, webhooks._ASK_HOLDING)]
    assert acts.dispatched == [(ROOM, SARAH, "what slipped?")]  # remembered by email


def test_reset_clears_the_ask_memory_under_the_email(acts):
    _post(acts, msg={"text": "/reset"})
    assert acts.sent == [(ROOM, RESET_REPLY)]
    assert acts.deleted == [f"telegram:ask:{SARAH}"] and acts.closed == 1  # the full key


def test_an_unknown_email_acts_on_nothing(acts):
    acts.db.member = None
    for text in ("/approve #a1b2c3d4", "/skip", "/off tomorrow", "/ask q", "/reset"):
        assert _post(acts, msg={"text": text}).json() == {"status": "unknown_member"}
    assert acts.sent == [(ROOM, TEAM_PAGE_HINT)] * 5  # the identity gate sits above the dispatch
    assert acts.decided == acts.skipped == acts.offs == acts.dispatched == acts.deleted == []
    assert acts.closed == 0


# --- the Webex /ask task: the Slack body (test_slack_ask) with the room and the email


class _Redis:
    def __init__(self):
        self.data, self.closed = {}, 0

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value, ex=None):
        self.data[key] = value

    async def aclose(self):
        self.closed += 1


class _Session:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _wire_ask(monkeypatch, *, answer="Two items slipped", post_error=None):
    box = SimpleNamespace(asked=[], posted=[], redis=_Redis())

    class FakeAsk:
        def __init__(self, session):
            pass

        async def answer(self, question, history=None):
            box.asked.append(question)
            if isinstance(answer, Exception):
                raise answer
            return answer

    class FakeWebex:
        def __init__(self, token, base_url=None):
            box.client = (token, base_url)

        async def send_to_room(self, room_id, markdown):
            if post_error is not None:
                raise post_error
            box.posted.append((room_id, markdown))

    monkeypatch.setattr(standup_tasks, "create_task_session", _Session)
    monkeypatch.setattr(standup_tasks, "AskService", FakeAsk)
    monkeypatch.setattr(standup_tasks, "WebexClient", FakeWebex)
    monkeypatch.setattr(standup_tasks.standup_state, "get_redis", lambda: box.redis)
    monkeypatch.setattr(settings, "webex_bot_token", "tok")
    monkeypatch.setattr(settings, "webex_api_base", "https://webex.example/api/v1")
    return box


async def test_the_webex_ask_task_answers_to_the_room_and_remembers_by_email(monkeypatch):
    box = _wire_ask(monkeypatch)
    assert await standup_tasks._answer_webex_ask(ROOM, SARAH, "what slipped?") == {
        "status": "answered"
    }
    assert box.asked == ["what slipped?"]
    assert box.posted == [(ROOM, "Two items slipped")]
    assert box.client == ("tok", "https://webex.example/api/v1")
    assert json.loads(box.redis.data[f"telegram:ask:{SARAH}"]) == [
        {"role": "user", "content": "what slipped?"},
        {"role": "assistant", "content": "Two items slipped"},
    ]
    assert box.redis.closed == 1
    assert standup_tasks.answer_webex_ask.name == "app.tasks.standup_tasks.answer_webex_ask"


async def test_a_refused_webex_ask_post_is_logged_not_raised(monkeypatch, caplog):
    box = _wire_ask(
        monkeypatch,
        answer=RuntimeError("llm down"),
        post_error=WebexError(403, "blocked: Webex is not live"),
    )
    out = await standup_tasks._answer_webex_ask(ROOM, SARAH, "mood?")
    assert out == {"status": "failed"}  # the failed turn, not the refused post
    assert box.posted == [] and box.redis.data == {} and box.redis.closed == 1
    assert "blocked: Webex is not live" in caplog.text


def test_unknown_email_gets_the_team_page_hint(webex):
    webex.db.member = None
    r = _post(webex)
    assert r.json() == {"status": "unknown_member"}
    assert webex.sent == [(ROOM, TEAM_PAGE_HINT)] and webex.ran == []


def test_self_message_is_ignored(webex):
    r = _post(webex, msg={"personEmail": BOT})
    assert r.json() == {"ignored": True}
    assert webex.sent == [] and webex.ran == [] and webex.db.stmt is None


def test_plain_text_in_a_group_room_is_ignored(acts):
    r = _post(acts, msg={"text": "shipped the retry job", "roomType": "group"})
    assert r.json() == {"ignored": True}
    assert acts.db.stmt is None and acts.sent == [] and acts.answered == []


NEXT_Q = "What are you working on **today**?"
NO_ROUND = "There's no active standup for you right now. 🙂"


def test_dm_answer_records_under_the_stored_email_and_asks_the_next_question(acts):
    acts.answer = AnswerResult(reply=NEXT_Q, round_id="r1")
    r = _post(
        acts,
        msg={"text": "Shipped the retry job", "roomType": "direct", "personEmail": "Sarah@Northwind.dev"},
    )
    assert r.status_code == 200 and r.json() == {"status": "handled"}
    assert acts.answered == [(SARAH, "Shipped the retry job")]
    assert acts.sent == [(ROOM, NEXT_Q)] and acts.round_closed == []


def test_last_answer_closes_the_round(acts):
    acts.answer = AnswerResult(
        reply="✅ Thanks, your standup is recorded!", round_id="r1", round_complete=True
    )
    _post(acts, msg={"text": "Done", "roomType": "direct"})
    assert acts.sent == [(ROOM, acts.answer.reply)] and acts.round_closed == [("r1",)]


def test_dm_without_an_active_standup_gets_the_no_standup_line(acts):
    acts.answer = AnswerResult(reply=NO_ROUND)
    r = _post(acts, msg={"text": "Shipped the retry job", "roomType": "direct"})
    assert r.json() == {"status": "handled"}
    assert acts.sent == [(ROOM, NO_ROUND)] and acts.round_closed == []


def test_dm_answer_with_no_reply_sends_nothing(acts):
    r = _post(acts, msg={"text": "  Shipped the retry job  ", "roomType": "direct"})
    assert r.json() == {"status": "handled"}
    assert acts.answered == [(SARAH, "Shipped the retry job")]
    assert acts.sent == [] and acts.round_closed == []


def test_dm_from_an_unknown_email_gets_the_team_page_hint(acts):
    acts.db.member = None
    r = _post(acts, msg={"text": "Shipped the retry job", "roomType": "direct"})
    assert r.json() == {"status": "unknown_member"}
    assert acts.sent == [(ROOM, TEAM_PAGE_HINT)] and acts.answered == []


def test_an_empty_dm_is_ignored(acts):
    r = _post(acts, msg={"text": "   ", "roomType": "direct"})
    assert r.json() == {"ignored": True}
    assert acts.db.stmt is None and acts.sent == [] and acts.answered == []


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
