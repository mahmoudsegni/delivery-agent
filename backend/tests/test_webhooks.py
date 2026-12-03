"""Pure tests for the GitHub webhook (issue #84): no network, no DB, no broker.

TestClient drives the real middleware stack; the celery task's .delay is
swapped for a recorder so "scheduled" means "called", never "ran".
"""

import hashlib
import hmac

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.tasks.tfs_tasks import sync_tfs_tasks

SECRET = "wh-sec"
BODY = b'{"action":"opened"}'


def _sig(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _post(client, secret: str = SECRET):
    return client.post(
        "/api/v1/webhooks/github",
        content=BODY,
        headers={"X-Hub-Signature-256": _sig(BODY, secret)},
    )


@pytest.fixture()
def client():
    return TestClient(app)


@pytest.fixture()
def dispatched(monkeypatch):
    calls: list[int] = []
    monkeypatch.setattr(sync_tfs_tasks, "delay", lambda: calls.append(1))
    return calls


@pytest.fixture()
def github_on():
    before = (settings.integration_provider, settings.github_webhook_secret)
    settings.integration_provider, settings.github_webhook_secret = "github", SECRET
    yield
    settings.integration_provider, settings.github_webhook_secret = before


def test_valid_signature_schedules_sync(client, dispatched, github_on):
    r = _post(client)
    assert r.status_code == 202 and r.json() == {"status": "sync_scheduled"}
    assert dispatched == [1]


def test_wrong_signature_is_rejected(client, dispatched, github_on):
    assert _post(client, secret="other").status_code == 401
    assert client.post("/api/v1/webhooks/github", content=BODY).status_code == 401  # no header
    assert dispatched == []


def test_non_ascii_header_is_a_401_not_a_crash(client, dispatched, github_on):
    # httpx only takes non-ASCII header values as raw bytes (what a hostile
    # client would put on the wire; Starlette decodes them latin-1).
    r = client.post(
        "/api/v1/webhooks/github",
        content=BODY,
        headers={"X-Hub-Signature-256": "sha256=é".encode("latin-1")},
    )
    assert r.status_code == 401
    assert dispatched == []


def test_other_provider_or_no_secret_is_503(client, dispatched, github_on):
    settings.github_webhook_secret = ""  # provider on, secret missing
    assert _post(client).status_code == 503
    settings.github_webhook_secret, settings.integration_provider = SECRET, "mock"
    assert _post(client).status_code == 503
    assert dispatched == []


def test_webhook_bypasses_the_passcode_gate(client, dispatched, github_on):
    settings.passcode = "sesame"
    try:
        assert _post(client).status_code == 202
    finally:
        settings.passcode = ""
    assert dispatched == [1]
