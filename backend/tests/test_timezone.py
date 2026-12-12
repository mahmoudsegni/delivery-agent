"""BEAT_TIMEZONE drives Celery's timezone and the team's calendar day: pure, no DB."""

from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.config import Settings, settings, team_today
from app.services import brief_service, confidence_service
from app.services.brief_service import BriefService
from app.services.confidence_service import ConfidenceService
from app.tasks.celery_app import celery_app


def test_valid_zones_are_kept():
    assert Settings(beat_timezone="Asia/Riyadh").beat_timezone == "Asia/Riyadh"
    assert Settings(beat_timezone="Africa/Tunis").beat_timezone == "Africa/Tunis"


@pytest.mark.parametrize("zone", ["Riyadh", "Mars/Olympus", ""])
def test_a_non_iana_name_is_refused(zone):
    with pytest.raises(ValidationError) as excinfo:
        Settings(beat_timezone=zone)
    assert "BEAT_TIMEZONE" in str(excinfo.value)


def test_a_hosts_timezone_variable_never_reaches_the_setting(monkeypatch):
    # pydantic-settings reads env names case-insensitively and shells export this
    # one (empty on some CI boxes): the reason the field is not called ``timezone``.
    monkeypatch.setenv("TIMEZONE", "Asia/Tokyo")
    monkeypatch.setenv("timezone", "")
    assert Settings().beat_timezone == "UTC"


def test_celery_evaluates_crontabs_in_the_configured_zone():
    assert celery_app.conf.timezone == settings.beat_timezone
    assert celery_app.conf.enable_utc is True


def test_team_today_is_the_beat_zones_calendar_day(monkeypatch):
    # 02:30 UTC is still 21:30 on the 11th in New York, and already 11:30 on the 12th in Tokyo.
    at = datetime(2026, 12, 12, 2, 30, tzinfo=timezone.utc)
    monkeypatch.setattr(settings, "beat_timezone", "America/New_York")
    assert team_today(at) == date(2026, 12, 11)
    monkeypatch.setattr(settings, "beat_timezone", "Asia/Tokyo")
    assert team_today(at) == date(2026, 12, 12)
    monkeypatch.setattr(settings, "beat_timezone", "UTC")
    assert team_today(at) == date(2026, 12, 12)


async def test_a_snapshot_and_a_brief_are_stamped_with_the_team_day(monkeypatch):
    """Both defaults read the team's day, not the container's (UTC) one."""
    stamped = date(2024, 2, 29)
    monkeypatch.setattr(confidence_service, "team_today", lambda: stamped)
    monkeypatch.setattr(brief_service, "team_today", lambda: stamped)
    seen: dict = {}

    class Stop(Exception):
        pass

    class DB:
        """The three calls a stored record makes: execute (the lookup), add, flush."""

        async def execute(self, stmt):
            return SimpleNamespace(scalar_one_or_none=lambda: None)

        def add(self, obj) -> None:
            pass

        async def flush(self) -> None:
            pass

    async def factors(_self, _sprint_id):
        return {
            "scope_remaining": 50.0,
            "velocity_vs_plan": 50.0,
            "open_blockers": 100.0,
            "untested_surface": 100.0,
            "raw": {},
        }

    async def get_for_date(_self, on_date):  # stop right after the default is resolved
        seen["brief"] = on_date
        raise Stop

    # The fakes take `_self` because they are patched onto the classes.
    monkeypatch.setattr(ConfidenceService, "compute_sprint_factors", factors)
    monkeypatch.setattr(BriefService, "get_for_date", get_for_date)

    snap = await ConfidenceService(DB()).snapshot_sprint("s1")
    with pytest.raises(Stop):
        await BriefService(DB()).generate()
    assert snap is not None
    assert (snap.snapshot_date, seen["brief"]) == (stamped, stamped)
