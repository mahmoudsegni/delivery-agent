"""Every Settings field must reach the containers (issue #88).

Third instance of one bug class (#72 watchdogs, #73 env anchor): a setting
added to config.py but never added to the compose anchor silently does not
exist under `docker compose up`. These tests parse docker-compose.yml with a
regex (no PyYAML) the same way the scout script did and fail the moment a
field is unreachable.
"""

import re
from pathlib import Path

from app.config import Settings

ROOT = Path(__file__).resolve().parents[2]
compose = ROOT.joinpath("docker-compose.yml").read_text()
anchor, services = compose.split("services:", 1)
# Two-space-indented keys only, so per-service overrides don't leak in.
anchor_keys = set(re.findall(r"^\s{2}([A-Z_]+):\s", anchor, re.M))
service_keys = set(re.findall(r"^\s+([A-Z_]+):\s", services, re.M))

# Set on purpose only on the service that reads them — each must still exist
# somewhere in the file.
PER_SERVICE_ONLY = {
    "passcode",
    "ics_token",
    "mcp_token",
    "claude_code_oauth_token",
    "claude_code_model",
    "claude_code_timeout_seconds",
    "claude_code_workspace_dir",
}


def test_every_setting_reaches_compose():
    missing = [
        f for f in Settings.model_fields if f.upper() not in anchor_keys and f not in PER_SERVICE_ONLY
    ]
    assert missing == []


def test_per_service_allowlist_is_real():
    assert all(f.upper() in service_keys for f in PER_SERVICE_ONLY)


def test_env_example_lists_every_setting():
    env = Path(__file__).resolve().parents[1].joinpath(".env.example").read_text()
    missing = [f for f in Settings.model_fields if not re.search(rf"^{f.upper()}=", env, re.M)]
    assert missing == []


def test_the_providers_and_guardrails_are_in_the_shared_anchor():
    assert {
        "GITHUB_REPO",
        "GITHUB_TOKEN",
        "JIRA_URL",
        "LINEAR_API_KEY",
        "GITLAB_TOKEN",
        "CODING_AGENT_COST_CEILING",
        "REQUIRE_TESTS",
        "DEEP_AGENT_MODEL",
    } <= anchor_keys
