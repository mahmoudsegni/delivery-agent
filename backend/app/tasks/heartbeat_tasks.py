"""Scheduler liveness (issue #116): one row in app_settings so /health can
tell when beat — or the worker executing its jobs — died."""

import asyncio
from datetime import datetime, timezone

from app.models.app_setting import AppSetting
from app.tasks.celery_app import celery_app
from app.tasks.db import create_task_session

BEAT_HEARTBEAT_KEY = "beat_heartbeat"


async def _touch() -> str:
    async with create_task_session() as session:
        setting = await session.get(AppSetting, BEAT_HEARTBEAT_KEY)
        if setting is None:
            setting = AppSetting(key=BEAT_HEARTBEAT_KEY, value={})
            session.add(setting)
        setting.value = {"at": datetime.now(timezone.utc).isoformat()}
        await session.commit()
    return "ok"


@celery_app.task()
def beat_heartbeat_task() -> str:
    """Beat job (every 60s): touch the heartbeat row. No autoretry — the next
    tick is the retry."""
    return asyncio.run(_touch())
