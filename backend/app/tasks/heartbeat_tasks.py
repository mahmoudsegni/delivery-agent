"""Scheduler liveness (issue #116): one row in app_settings so /health and the
Command Center (#124) can tell when beat — or the worker executing its jobs —
died."""

import asyncio
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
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


async def beat_health(db: AsyncSession) -> dict | None:
    """The ``scheduler`` block /health and the Command Center both report:
    None until beat has ever ticked, else its age and whether it is fresh."""
    beat = (
        await db.execute(select(AppSetting).where(AppSetting.key == BEAT_HEARTBEAT_KEY))
    ).scalar_one_or_none()
    at = (beat.value or {}).get("at") if beat is not None else None
    if not at:
        return None
    ts = datetime.fromisoformat(at)
    if ts.tzinfo is None:  # naive timestamps (SQLite/demo) are UTC
        ts = ts.replace(tzinfo=timezone.utc)
    age = (datetime.now(timezone.utc) - ts).total_seconds()
    return {
        "last_beat_at": ts.isoformat(),
        "age_seconds": round(age),
        "ok": age <= settings.beat_stale_seconds,
    }


@celery_app.task()
def beat_heartbeat_task() -> str:
    """Beat job (every 60s): touch the heartbeat row. No autoretry — the next
    tick is the retry."""
    return asyncio.run(_touch())
