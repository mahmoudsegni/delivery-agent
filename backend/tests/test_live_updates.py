"""Pure tests for the live-update bridge (issue #83). No network, no DB.

Fake redis records what publish_event puts on the wire; approve/reject are
called directly with a fake session and a stubbed publish_event (same style
as test_proposal_edit); the recorder gets a fake task session; the subscriber
loop gets a fake pubsub yielding one message and is cancelled like the
lifespan does it.
"""

import asyncio
import uuid
from types import SimpleNamespace

import pytest

from app.api.v1 import agent
from app.models.proposal import Proposal
from app.services import run_event_service
from app.services.run_event_service import RunEventRecorder
from app.ws import publisher

DECISION_MSG = {"type": "invalidate", "keys": [["agent-proposals"], ["decisions"]]}
RUN_MSG = {"type": "invalidate", "keys": [["coding-runs"], ["run-events", "r1"]]}


async def _capture(monkeypatch, module, name="publish_event"):
    """Stub module.<name> with an async recorder; returns the list it fills."""
    published = []

    async def fake(msg):
        published.append(msg)

    monkeypatch.setattr(module, name, fake)
    return published


class FakeRedis:
    """redis.asyncio.Redis stand-in: records publishes, can serve one pubsub."""

    def __init__(self, pubsub=None):
        self.published = []
        self.closed = False
        self._pubsub = pubsub

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self.closed = True

    async def publish(self, channel, data):
        self.published.append((channel, data))

    def pubsub(self):
        return self._pubsub


async def test_publish_event_publishes_json_and_closes(monkeypatch):
    r = FakeRedis()
    monkeypatch.setattr(publisher, "get_redis", lambda: r)
    await publisher.publish_event(DECISION_MSG)
    assert r.published == [
        ("agent_events", '{"type": "invalidate", "keys": [["agent-proposals"], ["decisions"]]}')
    ]
    assert r.closed


async def test_publish_event_never_raises(monkeypatch):
    def down():
        raise ConnectionError("redis down")

    monkeypatch.setattr(publisher, "get_redis", down)
    await publisher.publish_event(DECISION_MSG)  # must not raise


# --- emit point 1: approve / reject -----------------------------------------


class FakeSession:
    def __init__(self, proposal):
        self.proposal = proposal

    async def execute(self, stmt):
        return SimpleNamespace(scalar_one_or_none=lambda: self.proposal)

    async def commit(self):
        pass

    async def refresh(self, obj):
        pass


def _proposal(state="pending_review"):
    return Proposal(id=str(uuid.uuid4()), type="release_notes", state=state, content={})


async def _decide(action, proposal):
    return await getattr(agent, f"{action}_proposal")(
        uuid.UUID(proposal.id),
        agent.ApproveRejectRequest(reason="looks right"),
        x_user_name="Sarah%20Chen",
        db=FakeSession(proposal),
    )


@pytest.mark.parametrize("action", ["approve", "reject"])
async def test_decision_publishes_invalidation(monkeypatch, action):
    published = await _capture(monkeypatch, agent)

    async def noop_execute(*args):
        pass

    monkeypatch.setattr(agent.proposal_executor, "execute", noop_execute)
    res = await _decide(action, _proposal())
    assert res.state == ("approved" if action == "approve" else "rejected")
    assert published == [DECISION_MSG]


async def test_guarded_decision_publishes_nothing(monkeypatch):
    published = await _capture(monkeypatch, agent)
    with pytest.raises(agent.HTTPException) as exc:
        await _decide("approve", _proposal(state="approved"))
    assert exc.value.status_code == 400
    assert published == []


# --- emit point 2: run events (one choke point) ------------------------------


class FakeTaskSession:
    def __init__(self):
        self.added = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    async def execute(self, stmt):
        return SimpleNamespace(scalar=lambda: None)  # MAX(seq) on an empty run

    def add(self, row):
        self.added.append(row)

    async def commit(self):
        pass


async def test_run_event_publishes_run_invalidation(monkeypatch):
    published = await _capture(monkeypatch, run_event_service)
    session = FakeTaskSession()
    monkeypatch.setattr(run_event_service, "create_task_session", lambda: session)
    await RunEventRecorder("r1").emit("status", "PR opened")
    assert session.added[0].seq == 1  # the row still lands first
    assert published == [RUN_MSG]


# --- API side: Redis → WebSocket fan-out -------------------------------------


async def test_bridge_broadcasts_published_messages(monkeypatch):
    class PubSub:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

        async def subscribe(self, channel):
            assert channel == publisher.CHANNEL

        async def listen(self):
            yield {"type": "subscribe", "data": 1}  # ack, must be skipped
            yield {"type": "message", "data": '{"type": "invalidate", "keys": [["decisions"]]}'}
            await asyncio.Event().wait()  # park until the test cancels us

    redis = FakeRedis(pubsub=PubSub())
    sent = []
    got_one = asyncio.Event()

    async def broadcast(msg, channel="default"):
        sent.append(msg)
        got_one.set()

    monkeypatch.setattr(publisher, "get_redis", lambda: redis)
    monkeypatch.setattr(publisher, "ws_manager", SimpleNamespace(broadcast=broadcast))
    task = asyncio.create_task(publisher.redis_to_websockets())
    await asyncio.wait_for(got_one.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert sent == [{"type": "invalidate", "keys": [["decisions"]]}]
    assert redis.closed  # cancellation still released the client
