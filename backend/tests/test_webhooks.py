"""Pure tests for the provider webhooks (issues #84, #86) and the Azure DevOps
shared-secret route (#136): no network, no DB, no broker.

TestClient drives the real middleware stack; the celery task's .delay is
swapped for a recorder so "scheduled" means "called", never "ran".
"""

import base64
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


# --- Jira + Linear webhooks (issue #86): one shared verifier, three routes ---

JIRA_SECRET = "It's a Secret to Everybody"  # Atlassian's published test vector
JIRA_BODY = b"Hello World!"
ATLASSIAN_SIGNATURE = "a4771c39fbe90f317c7824e83ddef3caae9cb3d976c214ace1f2937e133263c9"


def _hmac_hex(body: bytes, secret: str) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


@pytest.fixture()
def jira_on():
    before = (settings.integration_provider, settings.jira_webhook_secret)
    settings.integration_provider, settings.jira_webhook_secret = "jira", JIRA_SECRET
    yield
    settings.integration_provider, settings.jira_webhook_secret = before


@pytest.fixture()
def linear_on():
    before = (settings.integration_provider, settings.linear_webhook_secret)
    settings.integration_provider, settings.linear_webhook_secret = "linear", SECRET
    yield
    settings.integration_provider, settings.linear_webhook_secret = before


def _post_jira(client, header="X-Hub-Signature", value=None):
    return client.post(
        "/api/v1/webhooks/jira",
        content=JIRA_BODY,
        headers={} if value is None else {header: value},
    )


def _post_linear(client, value=None):
    return client.post(
        "/api/v1/webhooks/linear",
        content=BODY,
        headers={} if value is None else {"Linear-Signature": value},
    )


def test_jira_valid_signature_schedules_sync(client, dispatched, jira_on):
    # secret, payload and header exactly as Atlassian prints them.
    assert _hmac_hex(JIRA_BODY, JIRA_SECRET) == ATLASSIAN_SIGNATURE
    r = _post_jira(client, value="sha256=" + ATLASSIAN_SIGNATURE)
    assert r.status_code == 200 and r.json() == {"status": "sync_scheduled"}
    assert dispatched == [1]


def test_jira_rejects_every_other_shape(client, dispatched, jira_on):
    good = "sha256=" + ATLASSIAN_SIGNATURE
    assert _post_jira(client, value="sha256=" + "0" * 64).status_code == 401  # other secret
    assert _post_jira(client).status_code == 401  # no header
    assert _post_jira(client, header="X-Hub-Signature-256", value=good).status_code == 401
    assert _post_jira(client, value=ATLASSIAN_SIGNATURE).status_code == 401  # bare hex
    assert dispatched == []


def test_linear_valid_signature_schedules_sync(client, dispatched, linear_on):
    r = _post_linear(client, value=_hmac_hex(BODY, SECRET))
    assert r.status_code == 200 and r.json() == {"status": "sync_scheduled"}
    assert dispatched == [1]


def test_linear_rejects_a_prefixed_signature(client, dispatched, linear_on):
    # Formats differ per vendor: Linear signs bare hex, so a sha256= prefix is
    # not its format even when the digest is right.
    good = _hmac_hex(BODY, SECRET)
    assert _post_linear(client, value="sha256=" + good).status_code == 401
    assert _post_linear(client, value=_hmac_hex(BODY, "other")).status_code == 401
    assert _post_linear(client).status_code == 401
    assert dispatched == []


def test_jira_and_linear_without_provider_or_secret_are_503(client, dispatched, jira_on):
    settings.jira_webhook_secret = ""  # provider on, secret missing
    assert _post_jira(client, value="sha256=x").status_code == 503
    settings.jira_webhook_secret, settings.integration_provider = JIRA_SECRET, "mock"
    assert _post_jira(client, value="sha256=" + ATLASSIAN_SIGNATURE).status_code == 503
    settings.integration_provider, settings.linear_webhook_secret = "linear", ""
    assert _post_linear(client, value="x").status_code == 503
    settings.linear_webhook_secret, settings.integration_provider = SECRET, "jira"
    assert _post_linear(client, value=_hmac_hex(BODY, SECRET)).status_code == 503
    assert dispatched == []


def test_jira_webhook_bypasses_the_passcode_gate(client, dispatched, jira_on):
    # Same exemption prefix for all three: /api/v1/webhooks (main.py).
    settings.passcode = "sesame"
    try:
        assert _post_jira(client, value="sha256=" + ATLASSIAN_SIGNATURE).status_code == 200
    finally:
        settings.passcode = ""
    assert dispatched == [1]


# --- Azure DevOps service hook (issue #136): ADO signs nothing, so the
# subscription carries a static shared secret in a header or as basic-auth password.

ADO_BODY = b'{"eventType":"workitem.updated","resource":{"id":4140,"rev":3}}'


def _basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def _post_ado(client, headers):
    return client.post("/api/v1/webhooks/azure-devops", content=ADO_BODY, headers=headers)


@pytest.fixture()
def ado_on():
    before = (settings.integration_provider, settings.tfs_webhook_secret)
    settings.integration_provider, settings.tfs_webhook_secret = "tfs", SECRET
    yield
    settings.integration_provider, settings.tfs_webhook_secret = before


def test_ado_secret_header_schedules_sync(client, dispatched, ado_on):
    r = _post_ado(client, {"X-DevOps-Secret": SECRET})
    assert r.status_code == 200 and r.json() == {"status": "sync_scheduled"}
    assert dispatched == [1]


def test_ado_basic_auth_password_schedules_sync(client, dispatched, ado_on):
    assert _post_ado(client, {"Authorization": _basic("delivery-agent", SECRET)}).status_code == 200
    assert dispatched == [1]


def test_ado_rejects_every_other_shape(client, dispatched, ado_on):
    assert _post_ado(client, {"X-DevOps-Secret": "other"}).status_code == 401
    assert _post_ado(client, {}).status_code == 401  # no headers
    assert _post_ado(client, {"Authorization": _basic("u", "nope")}).status_code == 401
    assert _post_ado(client, {"Authorization": _basic(SECRET, "pw")}).status_code == 401  # secret as username
    assert _post_ado(client, {"Authorization": "Basic !!!not-base64!!!"}).status_code == 401
    assert _post_ado(client, {"Authorization": "Bearer " + SECRET}).status_code == 401
    no_colon = "Basic " + base64.b64encode(b"no-colon").decode()
    assert _post_ado(client, {"Authorization": no_colon}).status_code == 401
    # latin-1 bytes on the wire, as a hostile client would send: 401, not a crash
    assert _post_ado(client, {"X-DevOps-Secret": "é".encode("latin-1")}).status_code == 401
    assert dispatched == []


def test_ado_without_provider_or_secret_is_503(client, dispatched, ado_on):
    good = {"X-DevOps-Secret": SECRET}
    settings.tfs_webhook_secret = ""  # provider on, secret missing
    assert _post_ado(client, good).status_code == 503
    settings.tfs_webhook_secret = SECRET
    for provider in ("dump", "github"):
        settings.integration_provider = provider
        assert _post_ado(client, good).status_code == 503
    assert dispatched == []


def test_ado_webhook_bypasses_the_passcode_gate(client, dispatched, ado_on):
    settings.passcode = "sesame"
    try:
        assert _post_ado(client, {"X-DevOps-Secret": SECRET}).status_code == 200
    finally:
        settings.passcode = ""
    assert dispatched == [1]


# --- GitLab webhook (issue #173): the secret token is ADO's shape; the whsec_
# signing token is Standard Webhooks — HMAC-SHA256 over "{id}.{timestamp}.{body}"
# with the base64-decoded key, sent as "webhook-signature: v1,<base64>".

GITLAB_BODY = b'{"object_kind":"issue","object_attributes":{"action":"update"}}'
KEY = b"wh-sec"


def _whsec(key: bytes) -> str:
    return "whsec_" + base64.b64encode(key).decode()


def _signed(key: bytes, msg_id: str, ts: str, body: bytes = GITLAB_BODY) -> str:
    mac = hmac.new(key, f"{msg_id}.{ts}.".encode() + body, hashlib.sha256).digest()
    return "v1," + base64.b64encode(mac).decode()


def _post_gitlab(client, headers, body: bytes = GITLAB_BODY):
    return client.post("/api/v1/webhooks/gitlab", content=body, headers=headers)


@pytest.fixture()
def gitlab_on():
    before = (settings.integration_provider, settings.gitlab_webhook_secret)
    settings.integration_provider, settings.gitlab_webhook_secret = "gitlab", SECRET
    yield
    settings.integration_provider, settings.gitlab_webhook_secret = before


@pytest.fixture()
def gitlab_signed(gitlab_on):
    settings.gitlab_webhook_secret = _whsec(KEY)
    return {"webhook-id": "f5e5f430", "webhook-timestamp": "1744578123"}


def test_gitlab_secret_token_schedules_sync(client, dispatched, gitlab_on):
    r = _post_gitlab(client, {"X-Gitlab-Token": SECRET, "X-Gitlab-Event": "Issue Hook"})
    assert r.status_code == 200 and r.json() == {"status": "sync_scheduled"}
    assert dispatched == [1]


def test_gitlab_secret_token_rejects_every_other_shape(client, dispatched, gitlab_on):
    signed = {  # a webhook-signature authenticates nothing in secret-token mode
        "webhook-signature": _signed(KEY, "f5e5f430", "1744578123"),
        "webhook-id": "f5e5f430",
        "webhook-timestamp": "1744578123",
    }
    for headers in (
        {"X-Gitlab-Token": "other"},
        {},
        {"X-Gitlab-Token": SECRET + " "},  # exact, no trim
        {"X-Gitlab-Token": "é".encode("latin-1")},  # 401, not a crash
        signed,
    ):
        r = _post_gitlab(client, headers)
        assert r.status_code == 401 and r.json()["detail"] == "Bad shared secret"
    assert dispatched == []


def test_gitlab_without_provider_or_secret_is_503(client, dispatched, gitlab_on):
    good = {"X-Gitlab-Token": SECRET}
    settings.gitlab_webhook_secret = ""  # provider on, secret missing
    assert _post_gitlab(client, good).status_code == 503
    settings.gitlab_webhook_secret = SECRET
    for provider in ("mock", "github", "tfs"):
        settings.integration_provider = provider
        assert _post_gitlab(client, good).status_code == 503
    assert dispatched == []


def test_gitlab_webhook_bypasses_the_passcode_gate(client, dispatched, gitlab_on):
    settings.passcode = "sesame"
    try:
        assert _post_gitlab(client, {"X-Gitlab-Token": SECRET}).status_code == 200
    finally:
        settings.passcode = ""
    assert dispatched == [1]


def test_gitlab_signing_token_verifies_the_standard_webhooks_hmac(
    client, dispatched, gitlab_signed
):
    sig = _signed(KEY, "f5e5f430", "1744578123")
    r = _post_gitlab(client, {**gitlab_signed, "webhook-signature": sig})
    assert r.status_code == 200 and r.json() == {"status": "sync_scheduled"}
    assert dispatched == [1]


def test_gitlab_signing_token_accepts_any_listed_signature(client, dispatched, gitlab_signed):
    good = _signed(KEY, "f5e5f430", "1744578123")
    r = _post_gitlab(client, {**gitlab_signed, "webhook-signature": f"v1,bogus {good} v1,other"})
    assert r.status_code == 200
    assert dispatched == [1]


def test_gitlab_signing_token_rejects_tampering(client, dispatched, gitlab_signed):
    def sig(body=GITLAB_BODY, msg_id="f5e5f430", ts="1744578123", key=KEY):
        return _signed(key, msg_id, ts, body)

    good = sig()
    for headers in (
        {},  # no headers
        {"webhook-signature": good},  # right signature, but no id / timestamp headers
        {**gitlab_signed, "webhook-signature": sig(body=b"other body")},
        {**gitlab_signed, "webhook-signature": sig(msg_id="other")},
        {**gitlab_signed, "webhook-signature": sig(ts="0")},
        {**gitlab_signed, "webhook-signature": sig(key=b"other key")},
        # a GitHub-style sha256= prefix is not this vendor's format even with the digest right
        {**gitlab_signed, "webhook-signature": "sha256=" + good.removeprefix("v1,")},
        {**gitlab_signed, "webhook-signature": "v1,bogus " + sig(body=b"other body")},
        # latin-1 bytes on the wire: a bytes compare, 401 and no TypeError
        {**gitlab_signed, "webhook-signature": "é".encode("latin-1")},
    ):
        r = _post_gitlab(client, headers)
        assert r.status_code == 401 and r.json()["detail"] == "Bad signature"
    assert dispatched == []


def test_gitlab_signing_token_with_a_bad_key_is_401(client, dispatched, gitlab_signed):
    headers = {**gitlab_signed, "webhook-signature": _signed(KEY, "f5e5f430", "1744578123")}
    for token in ("whsec_not base64!!", "whsec_"):
        settings.gitlab_webhook_secret = token
        assert _post_gitlab(client, headers).status_code == 401
    # a bare "whsec_" is an EMPTY key: the signature it would compute must not pass either
    headers["webhook-signature"] = _signed(b"", "f5e5f430", "1744578123")
    assert _post_gitlab(client, headers).status_code == 401
    assert dispatched == []
