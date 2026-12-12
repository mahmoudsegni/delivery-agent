"""Pure tests for the Slack ``/ask`` answer task (sequel to #125): no network, no DB.

``create_task_session`` is a fake context manager, ``AskService`` and
``SlackClient`` are recorders and Redis is a dict — "answered" means the answer
went to the ``response_url`` with ``replace_original``, never "the network answered".
"""

import json
from types import SimpleNamespace

from app.config import settings
from app.integrations.slack_client import SlackError
from app.services.ask_service import ASK_FAILED
from app.tasks import standup_tasks
from app.tasks.celery_app import celery_app

URL = "https://hooks.slack.com/commands/T1/2/xyz"


class _Redis:
    """Just enough async Redis for the /ask memory: get, set, close."""

    def __init__(self, turns=None):
        self.data = {} if turns is None else {"telegram:ask:U1": json.dumps(turns)}
        self.closed = 0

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


def _wire(monkeypatch, *, answer="Two items slipped", post_error=None, turns=None):
    box = SimpleNamespace(asked=[], posted=[])
    box.redis = _Redis(turns)

    class FakeAsk:
        def __init__(self, session):
            pass

        async def answer(self, question, history=None):
            box.asked.append((question, history))
            if isinstance(answer, Exception):
                raise answer
            return answer

    class FakeSlack:
        def __init__(self, token):
            box.token = token

        async def respond(self, response_url, payload):
            if post_error is not None:
                raise post_error
            box.posted.append((response_url, payload))

    monkeypatch.setattr(standup_tasks, "create_task_session", _Session)
    monkeypatch.setattr(standup_tasks, "AskService", FakeAsk)
    monkeypatch.setattr(standup_tasks, "SlackClient", FakeSlack)
    monkeypatch.setattr(standup_tasks.standup_state, "get_redis", lambda: box.redis)
    monkeypatch.setattr(settings, "slack_bot_token", "xoxb-test")
    return box


async def test_the_answer_replaces_the_holding_line_and_is_remembered(monkeypatch):
    turn0 = [{"role": "user", "content": "q0"}, {"role": "assistant", "content": "a0"}]
    box = _wire(monkeypatch, turns=turn0)
    out = await standup_tasks._answer_slack_ask(URL, "U1", "what slipped?")
    assert out == {"status": "answered"}
    assert box.asked == [("what slipped?", turn0)]  # the earlier turns ride along
    [(url, payload)] = box.posted
    assert url == URL and box.token == "xoxb-test"
    assert payload == {
        "replace_original": True,
        "response_type": "ephemeral",
        "text": "Two items slipped",
    }
    assert json.loads(box.redis.data["telegram:ask:U1"]) == turn0 + [
        {"role": "user", "content": "what slipped?"},
        {"role": "assistant", "content": "Two items slipped"},
    ]
    assert box.redis.closed == 1


async def test_a_long_answer_is_capped_like_every_chat_reply(monkeypatch):
    box = _wire(monkeypatch, answer="x" * 5000)
    await standup_tasks._answer_slack_ask(URL, "U1", "q")
    [(_, payload)] = box.posted
    assert len(payload["text"]) == 4000
    [_, remembered] = json.loads(box.redis.data["telegram:ask:U1"])  # the cap is what's remembered
    assert len(remembered["content"]) == 4000


async def test_a_failed_turn_answers_the_failure_line_and_is_not_remembered(monkeypatch):
    box = _wire(monkeypatch, answer=RuntimeError("boom"))
    assert await standup_tasks._answer_slack_ask(URL, "U1", "mood?") == {"status": "failed"}
    [(_, payload)] = box.posted
    assert payload["text"] == ASK_FAILED and payload["replace_original"] is True
    assert box.redis.data == {}  # a failed turn appended nothing, as on Telegram
    assert box.redis.closed == 1


async def test_an_expired_response_url_is_logged_not_raised(monkeypatch):
    box = _wire(monkeypatch, post_error=SlackError(500, "expired"))
    assert await standup_tasks._answer_slack_ask(URL, "U1", "q") == {"status": "answered"}
    assert box.posted == [] and box.redis.closed == 1


def test_the_task_lives_in_a_module_the_worker_imports():
    assert standup_tasks.__name__ in celery_app.conf.include
    assert standup_tasks.answer_slack_ask.name == "app.tasks.standup_tasks.answer_slack_ask"
