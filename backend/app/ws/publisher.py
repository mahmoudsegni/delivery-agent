"""Redis pub/sub bridge for live updates (issue #83).

Coding-run transitions happen in the Celery worker process, whose
``ws_manager`` singleton has no clients, so mutation points publish
``{"type": "invalidate", "keys": [...]}`` here and the API process's
``redis_to_websockets`` (lifespan task in app.main) fans each message out to
every connected browser. ``keys`` are react-query keys exactly as the
frontend spells them (useApi.ts): ``["agent-proposals"]``, ``["decisions"]``,
``["coding-runs"]``, ``["run-events", run_id]``.
"""

import asyncio
import json
import logging

from app.integrations.standup_state import get_redis
from app.ws.manager import ws_manager

logger = logging.getLogger(__name__)

CHANNEL = "agent_events"
_BACKOFF_START = 1.0
_BACKOFF_MAX = 30.0


async def publish_event(message: dict) -> None:
    """Publish one JSON message on CHANNEL. Never raises: a down Redis must
    not fail the mutation that triggered the live update."""
    try:
        # Fresh client per call: in the Celery worker every task runs in its
        # own event loop, so a shared client would be bound to a dead one.
        async with get_redis() as r:
            await r.publish(CHANNEL, json.dumps(message))
    except Exception as exc:  # noqa: BLE001
        logger.warning("live-update publish failed: %s", exc)


async def redis_to_websockets() -> None:
    """Subscribe to CHANNEL forever; broadcast each message to WS clients.

    Reconnects with doubling backoff (1s → 30s) like telegram_bot's poller.
    Cancel the task to stop it (lifespan shutdown).
    """
    backoff = _BACKOFF_START
    while True:
        try:
            async with get_redis() as r, r.pubsub() as p:
                await p.subscribe(CHANNEL)
                backoff = _BACKOFF_START
                async for msg in p.listen():
                    if msg["type"] == "message":  # skip the subscribe ack
                        await ws_manager.broadcast(json.loads(msg["data"]))
        except Exception as exc:  # noqa: BLE001 - Redis down: back off and retry
            logger.warning("live-update bridge lost (%s); retrying in %.0fs", exc, backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, _BACKOFF_MAX)
