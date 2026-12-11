"""BEAT_TIMEZONE drives Celery's timezone (supersedes #85): pure, no DB."""

import pytest
from pydantic import ValidationError

from app.config import Settings, settings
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
