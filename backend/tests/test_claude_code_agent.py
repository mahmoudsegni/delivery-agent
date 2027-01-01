"""Pure tests for the Claude Code adapter (issue #205).

No CLI, no network, no real git (the last section runs the real ``_git``
against a ``/bin/sh`` git stub on PATH): the module's own staticmethods run for
real (diff counting, guardrails, repo resolution, preflight, the prompt);
``asyncio.create_subprocess_exec`` is replaced by a fake that hands back a proc
whose stdout / stderr are ``asyncio.StreamReader``s fed by hand; the git /
workspace / PR / LLM steps of ``run()`` / ``revise()`` are instance-level
recorders.
"""

import asyncio
import base64
import json
import logging
import os
from pathlib import Path

import pytest

from app.integrations import claude_code_coding_agent as mod
from app.integrations.claude_code_coding_agent import ClaudeCodeCodingAgent
from app.integrations.coding_agent import (
    AgentRunResult,
    AgentSpec,
    CIStatus,
    CodingAgentError,
    GuardrailViolation,
    MergeResult,
    NoRepoConfiguredError,
)

ORG = "https://dev.azure.com/acme"
CLONE = f"{ORG}/acme/_git/Repo"
PR_URL = f"{ORG}/acme/_git/Repo/pullrequest/42"
EIGHT = ("PATH", "HOME", "LANG", "LC_ALL", "TERM", "TMPDIR", "USER", "SHELL")
RESULT = {
    "type": "result",
    "subtype": "success",
    "total_cost_usd": 0.12,
    "num_turns": 3,
    "result": "Done.",
}


def spec(**kw):
    return AgentSpec(task_id="T-1", summary="Add a health endpoint", **kw)


def agent(tmp_path, **kw):
    kw.setdefault("default_repo", "Repo")
    kw.setdefault("pipeline_id", "")
    return ClaudeCodeCodingAgent(
        ORG,
        "acme",
        pat="pat",
        default_branch="main",
        workspace_root=str(tmp_path / "ws"),
        **kw,
    )


def line(**event):
    return (json.dumps(event) + "\n").encode()


def result_event(**over):
    return line(**{**RESULT, **over})


class _Proc:
    """A finished (or hanging) subprocess: two hand-fed StreamReaders."""

    def __init__(self, stdout=b"", *, stderr=b"warn\n", returncode: int | None = 0, hang=False):
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        if not hang:
            self.stdout.feed_data(stdout)
            self.stdout.feed_eof()
        self.stderr.feed_data(stderr)
        self.stderr.feed_eof()
        self.returncode = None if hang else returncode
        self.killed = False
        self.waits = 0

    def kill(self):
        self.killed = True
        self.returncode = -9

    async def wait(self):
        self.waits += 1
        return self.returncode


class _Sink:
    """A recording EventSink: ``(kind, message, payload)`` per emit."""

    def __init__(self):
        self.calls = []

    async def __call__(self, kind, message, payload):
        self.calls.append((kind, message, payload))


@pytest.fixture
def cli(monkeypatch):
    """The worker CAN run Claude: CLI found, token in settings, a recording exec."""
    seen = {}
    monkeypatch.setattr(mod.shutil, "which", lambda name: "/usr/bin/claude")
    monkeypatch.setattr(mod.settings, "claude_code_oauth_token", "tok")
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)

    async def exec_(*argv, **kwargs):
        seen["argv"] = list(argv)
        seen["cwd"], seen["env"], seen["limit"] = kwargs["cwd"], kwargs["env"], kwargs["limit"]
        proc = seen.pop("proc", None)
        return proc or _Proc(result_event())

    monkeypatch.setattr(mod.asyncio, "create_subprocess_exec", exec_)
    return seen


def _glued(a, *, paths):
    """Replace run()'s git / workspace / PR / LLM steps with recorders on the instance."""
    calls = []
    outcome = mod._ClaudeOutcome(summary="First line.\nsecond", cost=0.2, num_turns=2)

    async def prepare(workspace, clone_url, repo_name, base_branch):
        workspace.mkdir(parents=True, exist_ok=True)
        calls.append(("prepare", repo_name, clone_url, base_branch))

    async def run_claude(prompt, workspace):
        calls.append(("claude", prompt))
        return outcome

    async def stage(workspace):
        calls.append(("stage",))
        return "diff", 2, list(paths)

    async def commit(workspace, message):
        calls.append(("commit", message))

    async def git(workspace, *args):
        calls.append(("git", *args))
        return ""

    async def open_pr(repo_name, branch, spec, summary):
        calls.append(("pr", repo_name, branch))
        return "42", PR_URL

    a._prepare_workspace = prepare
    a._run_claude = run_claude
    a._stage_and_diff = stage
    a._commit = commit
    a._git = git
    a._open_pr = open_pr
    return calls


# ---- staticmethods ---------------------------------------------------------


def test_count_diff_lines_skips_headers_and_context():
    diff = "\n".join(
        [
            "diff --git a/x.py b/x.py",
            "--- a/x.py",
            "+++ b/x.py",
            "@@ -1,2 +1,2 @@",
            "-old",
            "+new",
            "\\ No newline at end of file",
            " context",
        ]
    )
    assert ClaudeCodeCodingAgent._count_diff_lines(diff) == 2
    assert ClaudeCodeCodingAgent._count_diff_lines("") == 0


def test_guardrails_size_boundary(monkeypatch):
    monkeypatch.setattr(mod.settings, "coding_agent_max_diff_lines", 10)
    monkeypatch.setattr(mod.settings, "coding_agent_allowed_dirs", "")
    monkeypatch.setattr(mod.settings, "require_tests", False)
    ClaudeCodeCodingAgent._enforce_pre_push_guardrails(10, ["x.py"])  # > not >=
    with pytest.raises(GuardrailViolation, match=r"Diff too large: 11 > 10 lines\."):
        ClaudeCodeCodingAgent._enforce_pre_push_guardrails(11, ["x.py"])


def test_guardrails_allowed_dirs(monkeypatch):
    monkeypatch.setattr(mod.settings, "coding_agent_max_diff_lines", 800)
    monkeypatch.setattr(mod.settings, "coding_agent_allowed_dirs", "backend/, frontend/")
    monkeypatch.setattr(mod.settings, "require_tests", False)
    ClaudeCodeCodingAgent._enforce_pre_push_guardrails(1, ["backend/app/x.py", "frontend/y.ts"])
    with pytest.raises(GuardrailViolation, match=r"disallowed paths: \['README.md'\]"):
        ClaudeCodeCodingAgent._enforce_pre_push_guardrails(1, ["README.md"])
    monkeypatch.setattr(mod.settings, "coding_agent_allowed_dirs", "")
    ClaudeCodeCodingAgent._enforce_pre_push_guardrails(1, ["README.md"])  # "" = any path


def test_guardrails_require_tests(monkeypatch):
    monkeypatch.setattr(mod.settings, "coding_agent_max_diff_lines", 800)
    monkeypatch.setattr(mod.settings, "coding_agent_allowed_dirs", "")
    monkeypatch.setattr(mod.settings, "require_tests", True)
    # "Test" matches case-insensitively
    ClaudeCodeCodingAgent._enforce_pre_push_guardrails(1, ["app/x.py", "app/Test_X.py"])
    with pytest.raises(
        GuardrailViolation, match="require_tests is on but the diff touches no test"
    ):
        ClaudeCodeCodingAgent._enforce_pre_push_guardrails(1, ["app/x.py"])
    monkeypatch.setattr(mod.settings, "require_tests", False)
    ClaudeCodeCodingAgent._enforce_pre_push_guardrails(1, ["app/x.py"])


def test_guardrails_report_size_before_paths(monkeypatch):
    monkeypatch.setattr(mod.settings, "coding_agent_max_diff_lines", 1)
    monkeypatch.setattr(mod.settings, "coding_agent_allowed_dirs", "backend/")
    with pytest.raises(GuardrailViolation, match="Diff too large: 2 > 1 lines."):
        ClaudeCodeCodingAgent._enforce_pre_push_guardrails(2, ["README.md"])


async def test_resolve_repo(tmp_path):
    a = agent(tmp_path)
    assert a._resolve_repo(None) == ("Repo", CLONE)
    assert a._resolve_repo("") == ("Repo", CLONE)
    assert a._resolve_repo("My.Repo-x_y") == ("My.Repo-x_y", f"{ORG}/acme/_git/My.Repo-x_y")
    assert a._resolve_repo(f"{ORG}/acme/_git/Other") == ("Other", f"{ORG}/acme/_git/Other")
    for bad in ("https://github.com/x/y", "https://dev.azure.com/acme-evil/acme/_git/y"):
        with pytest.raises(CodingAgentError, match="outside the configured ADO org"):
            a._resolve_repo(bad)
    with pytest.raises(CodingAgentError, match="Cannot derive a repository name"):
        a._resolve_repo(f"{ORG}/acme/_git")
    with pytest.raises(CodingAgentError, match="Invalid repository name"):
        a._resolve_repo("repo;rm")
    with pytest.raises(NoRepoConfiguredError):
        agent(tmp_path, default_repo="")._resolve_repo(None)


def test_preflight(cli, monkeypatch):
    monkeypatch.setattr(mod.shutil, "which", lambda name: None)
    with pytest.raises(CodingAgentError, match="Claude Code CLI not found"):
        ClaudeCodeCodingAgent._preflight()
    monkeypatch.setattr(mod.shutil, "which", lambda name: "/usr/bin/claude")
    monkeypatch.setattr(mod.settings, "claude_code_oauth_token", "")
    with pytest.raises(CodingAgentError, match="CLAUDE_CODE_OAUTH_TOKEN not configured"):
        ClaudeCodeCodingAgent._preflight()
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "envtok")
    assert ClaudeCodeCodingAgent._preflight() == "envtok"
    monkeypatch.setattr(mod.settings, "claude_code_oauth_token", "tok")
    assert ClaudeCodeCodingAgent._preflight() == "tok"  # settings wins over the env


def test_build_prompt(tmp_path, monkeypatch):
    monkeypatch.setattr(mod.settings, "coding_agent_max_diff_lines", 800)
    a = agent(tmp_path)
    p = a._build_prompt(spec())
    assert "- Implements the work item" in p
    assert "## Additional context\n(none)" in p
    assert "under 800 changed lines" in p
    assert "- Add or update tests covering the change" in p  # include_tests defaults True
    assert "Review feedback" not in p and "Only modify files under" not in p
    assert "Do NOT run any git commands" in p
    p = a._build_prompt(
        spec(
            acceptance=["GET /health returns 200"],
            notes="Be careful",
            target_dirs=["backend/"],
            include_tests=False,
        ),
        review_comment="Fix the typo",
    )
    assert "- GET /health returns 200" in p and "Be careful" in p
    assert (
        "## Review feedback to address\nA reviewer looked at your previous attempt on this branch:\nFix the typo"
        in p
    )
    assert "- Only modify files under: backend/." in p
    assert "- Add or update tests covering the change" not in p
    assert "Do NOT run any git commands" in p


def test_git_env_carries_the_pat_only_as_a_basic_header(tmp_path, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gk")
    env = agent(tmp_path)._git_env()
    token = base64.b64encode(b":pat").decode()
    assert env["GIT_CONFIG_COUNT"] == "1"
    assert env["GIT_CONFIG_KEY_0"] == "http.extraHeader"
    assert env["GIT_CONFIG_VALUE_0"] == f"Authorization: Basic {token}"
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GROQ_API_KEY"] == "gk"  # git keeps os.environ; only Claude's env is allowlisted


def test_relative_inspect_and_tool_result_text(tmp_path):
    a = agent(tmp_path)
    ws = tmp_path / "ws"
    assert a._relative(str(ws / "app" / "x.py"), ws) == "app/x.py"
    assert a._relative("/elsewhere/y.py", ws) == "/elsewhere/y.py"
    assert a._inspect_line("Read", {"file_path": str(ws / "a.py")}, ws) == "Reading a.py"
    assert a._inspect_line("Grep", {"pattern": "x" * 300}, ws) == f"Searching for {'x' * 200}"
    assert a._inspect_line("Glob", {"pattern": "*.py"}, ws) == "Searching for *.py"
    assert a._inspect_line("LS", {"path": str(ws / "src")}, ws) == "Listing src"
    text = ClaudeCodeCodingAgent._tool_result_text
    assert text({"content": "boom"}) == "boom"
    assert text({"content": [{"text": "a"}, {"text": "b"}, 1]}) == "a b"
    assert text({"content": None}) == ""


# ---- the stream ---------------------------------------------------------------


async def test_handle_event_maps_the_four_kinds(tmp_path):
    a = agent(tmp_path)
    sink = _Sink()
    a.event_sink = sink
    ws = tmp_path / "ws"
    st = mod._StreamState()
    big = "Hello there " * 100
    cmd = "pytest -q " * 30
    await a._handle_event(
        {
            "type": "system",
            "subtype": "init",
            "model": "opus",
            "tools": [f"T{i}" for i in range(40)],
        },
        st,
        ws,
    )
    await a._handle_event(
        {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "text", "text": big},
                    "not a dict",
                    {"type": "text", "text": "   "},
                    {
                        "type": "tool_use",
                        "name": "Edit",
                        "input": {"file_path": str(ws / "app/x.py")},
                    },
                    {"type": "tool_use", "name": "Write", "input": {"file_path": "/abs/out.txt"}},
                    {
                        "type": "tool_use",
                        "name": "Bash",
                        "input": {"command": cmd, "description": "tests"},
                    },
                    {"type": "tool_use", "name": "Read", "input": {"file_path": "a.py"}},
                    {"type": "tool_use", "name": "Grep", "input": {"pattern": "TODO"}},
                    {"type": "tool_use", "name": "LS", "input": {"path": str(ws / "src")}},
                    {"type": "tool_use", "name": "Unknown", "input": {}},
                ]
            },
        },
        st,
        ws,
    )
    await a._handle_event(
        {
            "type": "user",
            "message": {
                "content": [
                    {"type": "tool_result", "is_error": True, "content": "E" * 400},
                    {"type": "tool_result", "content": "fine"},
                ]
            },
        },
        st,
        ws,
    )
    await a._handle_event(
        {
            "type": "result",
            "subtype": "success",
            "total_cost_usd": 0.5,
            "num_turns": 7,
            "result": "Done.",
            "duration_ms": 1234,
        },
        st,
        ws,
    )
    await a._handle_event({"type": "whatever"}, st, ws)
    await a._handle_event({"type": "result"}, st, ws)

    assert [c[0] for c in sink.calls] == [
        "lifecycle",
        "assistant",
        "file_edit",
        "file_edit",
        "command",
        "inspect",
        "inspect",
        "inspect",
        "error",
        "result",
        "result",
    ]
    assert sink.calls[0] == (
        "lifecycle",
        "Claude Code session started (model opus)",
        {"tools": [f"T{i}" for i in range(30)]},
    )
    assert sink.calls[1] == ("assistant", big[:300], {"text": big})
    assert st.last_assistant_text == big  # the whitespace-only block did not overwrite it
    assert sink.calls[2] == (
        "file_edit",
        "Editing app/x.py",
        {"tool": "Edit", "file_path": str(ws / "app/x.py")},
    )
    assert sink.calls[3] == (
        "file_edit",
        "Writing /abs/out.txt",
        {"tool": "Write", "file_path": "/abs/out.txt"},
    )
    assert sink.calls[4] == (
        "command",
        f"Running: {cmd[:200]}",
        {"command": cmd, "description": "tests"},
    )
    assert [c[1] for c in sink.calls[5:8]] == ["Reading a.py", "Searching for TODO", "Listing src"]
    assert sink.calls[8] == ("error", f"Tool call failed: {'E' * 300}", {})
    assert sink.calls[9] == (
        "result",
        "Session finished: 7 turns",
        {"subtype": "success", "total_cost_usd": 0.5, "duration_ms": 1234},
    )
    assert sink.calls[10] == (
        "result",
        "Session finished: 0 turns",
        {"subtype": "", "total_cost_usd": 0.0, "duration_ms": None},
    )
    assert st.result_text == "" and st.cost == 0.0 and st.num_turns == 0


async def test_handle_event_model_falls_back_to_default(tmp_path):
    a = agent(tmp_path, model="sonnet")
    sink = _Sink()
    a.event_sink = sink
    await a._handle_event({"type": "system", "subtype": "init"}, mod._StreamState(), tmp_path)
    await a._handle_event(
        {"type": "system", "subtype": "init", "model": "opus"}, mod._StreamState(), tmp_path
    )
    a.model = ""
    await a._handle_event({"type": "system", "subtype": "init"}, mod._StreamState(), tmp_path)
    assert [c[1] for c in sink.calls] == [
        "Claude Code session started (model sonnet)",
        "Claude Code session started (model opus)",
        "Claude Code session started (model default)",
    ]


async def test_consume_stdout_skips_junk_and_oversized_lines(tmp_path, caplog):
    a = agent(tmp_path)
    sink = _Sink()
    a.event_sink = sink
    stream = asyncio.StreamReader(limit=128)
    stream.feed_data(b"x" * 230)  # over the limit with no newline yet → readline() ValueError
    with caplog.at_level(logging.WARNING, logger=mod.logger.name):
        consumer = asyncio.create_task(a._consume_stdout(stream, mod._StreamState(), tmp_path))
        await asyncio.sleep(0)  # the consumer hits the oversized line, then waits for more
        stream.feed_data(b"\nnot json\n\n" + result_event())
        stream.feed_eof()
        await consumer
    assert "Skipping Claude stream line over" in caplog.text  # the line is dropped, not fatal
    assert [c[0] for c in sink.calls] == ["result"]


async def test_consume_stderr_keeps_the_tail():
    stream = asyncio.StreamReader()
    stream.feed_data(b"x" * 2600 + b"tail")
    stream.feed_eof()
    st = mod._StreamState()
    await ClaudeCodeCodingAgent._consume_stderr(stream, st)
    assert st.stderr_tail == "x" * 1996 + "tail"


# ---- the subprocess contract ------------------------------------------------------


async def test_run_claude_success_argv_and_env(tmp_path, cli, monkeypatch):
    for key in EIGHT:
        monkeypatch.setenv(key, f"v-{key}")
    monkeypatch.setenv("GROQ_API_KEY", "gk")
    monkeypatch.setenv("DATABASE_URL", "postgresql://secret")
    a = agent(tmp_path)
    ws = tmp_path / "ws"
    out = await a._run_claude("PROMPT", ws)
    argv = cli["argv"]
    assert argv[:5] == ["claude", "-p", "PROMPT", "--output-format", "stream-json"]
    assert argv[argv.index("--allowed-tools") + 1] == mod._ALLOWED_TOOLS
    assert mod._ALLOWED_TOOLS.startswith("Read,Glob,Grep,LS,Write,Edit,MultiEdit,")
    assert "git" not in mod._ALLOWED_TOOLS
    assert argv[argv.index("--disallowed-tools") + 1] == "Bash(git:*),WebFetch,WebSearch"
    assert argv[argv.index("--max-turns") + 1] == "50"
    assert "--model" not in argv
    assert cli["cwd"] == str(ws)
    assert cli["limit"] == 10 * 1024 * 1024
    # The child env is EXACTLY the eight allowlisted keys + the OAuth token.
    assert cli["env"] == {**{k: f"v-{k}" for k in EIGHT}, "CLAUDE_CODE_OAUTH_TOKEN": "tok"}
    assert out == mod._ClaudeOutcome(summary="Done.", cost=0.12, num_turns=3)


async def test_run_claude_passes_the_model_only_when_set(tmp_path, cli):
    a = agent(tmp_path, model="sonnet")
    await a._run_claude("PROMPT", tmp_path)
    assert cli["argv"][-2:] == ["--model", "sonnet"]
    a.model = ""
    await a._run_claude("PROMPT", tmp_path)
    assert "--model" not in cli["argv"]


async def test_run_claude_empty_summary_and_detail_fallbacks(tmp_path, cli):
    a = agent(tmp_path)
    ws = tmp_path / "ws"
    cli["proc"] = _Proc(result_event(result="   "))
    assert (await a._run_claude("PROMPT", ws)).summary == "Claude Code session completed."
    cli["proc"] = _Proc(result_event(result=""), returncode=1, stderr=b"boom\n")
    with pytest.raises(CodingAgentError, match=r"exit 1, result success\): boom"):
        await a._run_claude("PROMPT", ws)
    cli["proc"] = _Proc(
        line(type="assistant", message={"content": [{"type": "text", "text": "Ran out of turns"}]})
        + result_event(subtype="error_max_turns", result=""),
        stderr=b"ignored\n",
    )
    with pytest.raises(CodingAgentError, match=r"result error_max_turns\): Ran out of turns"):
        await a._run_claude("PROMPT", ws)
    cli["proc"] = _Proc(b"", stderr=b"silent\n")
    with pytest.raises(CodingAgentError, match=r"exit 0, result missing\): silent"):
        await a._run_claude("PROMPT", ws)


async def test_run_claude_timeout_kills_the_process(tmp_path, cli):
    a = agent(tmp_path, timeout_seconds=1)
    proc = _Proc(hang=True)
    cli["proc"] = proc
    with pytest.raises(CodingAgentError, match="Claude Code timed out after 1s"):
        await a._run_claude("PROMPT", tmp_path)
    assert proc.killed and proc.waits == 1


async def test_run_claude_stream_error_becomes_a_coding_agent_error(tmp_path, cli, monkeypatch):
    a = agent(tmp_path)

    async def boom(stream, state, workspace):
        raise RuntimeError("boom")

    monkeypatch.setattr(a, "_consume_stdout", boom)
    proc = _Proc(returncode=None)
    cli["proc"] = proc
    with pytest.raises(CodingAgentError, match="stream processing failed: boom"):
        await a._run_claude("PROMPT", tmp_path)
    assert proc.killed  # an unfinished child is never left running on the error path


# ---- run() / revise() glue ---------------------------------------------------------


async def test_run_happy_path(tmp_path, cli, monkeypatch):
    monkeypatch.setattr(mod.settings, "require_tests", False)
    a = agent(tmp_path)
    sink = _Sink()
    a.event_sink = sink
    calls = _glued(a, paths=["backend/app/x.py"])
    sp = spec()
    result = await a.run(sp, "agent/T-1")
    assert calls == [
        ("prepare", "Repo", CLONE, "main"),
        ("git", "checkout", "-b", "agent/T-1"),
        ("claude", a._build_prompt(sp)),
        ("stage",),
        ("commit", "First line."),
        ("git", "push", "--force", "origin", "agent/T-1"),
        ("pr", "Repo", "agent/T-1"),
    ]
    assert result == AgentRunResult(
        branch_name="agent/T-1",
        diff="diff",
        diff_lines=2,
        pr_id="42",
        pr_url=PR_URL,
        cost=0.2,
        summary="First line.\nsecond",
    )
    assert sink.calls == [
        ("lifecycle", "Created branch agent/T-1", None),
        ("lifecycle", "Claude Code session starting", None),
        ("lifecycle", "Pushed branch", None),
        ("lifecycle", "Pull request #42 opened", {"pr_url": PR_URL}),
    ]
    assert not (tmp_path / "ws" / "T-1").exists()


async def test_run_empty_diff_stops_before_guardrails(tmp_path, cli, monkeypatch):
    monkeypatch.setattr(mod.settings, "require_tests", True)
    a = agent(tmp_path)
    calls = _glued(a, paths=[])
    result = await a.run(spec(), "agent/T-1")
    assert result.empty and result.summary == "Agent produced no changes." and result.cost == 0.2
    assert [c[0] for c in calls] == ["prepare", "git", "claude", "stage"]


async def test_run_guardrail_breach_never_commits_or_pushes(tmp_path, cli, monkeypatch):
    monkeypatch.setattr(mod.settings, "coding_agent_allowed_dirs", "backend/")
    monkeypatch.setattr(mod.settings, "require_tests", False)
    a = agent(tmp_path)
    calls = _glued(a, paths=["README.md"])
    with pytest.raises(GuardrailViolation, match="README.md"):
        await a.run(spec(), "agent/T-1")
    assert [c[0] for c in calls] == ["prepare", "git", "claude", "stage"]
    assert not (tmp_path / "ws" / "T-1").exists()


async def test_run_keeps_the_workspace_when_asked(tmp_path, cli, monkeypatch):
    monkeypatch.setattr(mod.settings, "require_tests", False)
    monkeypatch.setattr(mod.settings, "claude_code_keep_workspace", True)
    a = agent(tmp_path)
    _glued(a, paths=["x.py"])
    await a.run(spec(), "agent/T-1")
    assert (tmp_path / "ws" / "T-1").is_dir()


async def test_run_without_a_repo_fails_before_any_step(tmp_path, cli):
    a = agent(tmp_path, default_repo="")
    calls = _glued(a, paths=["x.py"])
    with pytest.raises(NoRepoConfiguredError):
        await a.run(spec(), "agent/T-1")
    assert calls == []


async def test_revise_appends_to_the_branch_and_keeps_the_pr(tmp_path, cli, monkeypatch):
    monkeypatch.setattr(mod.settings, "require_tests", False)
    a = agent(tmp_path)
    calls = _glued(a, paths=["x.py"])
    prev = AgentRunResult(branch_name="agent/T-1", pr_id="42", pr_url="https://pr/42")
    sp = spec()
    result = await a.revise(sp, prev, "Fix the typo")
    assert calls == [
        ("prepare", "Repo", CLONE, "agent/T-1"),
        ("claude", a._build_prompt(sp, review_comment="Fix the typo")),
        ("stage",),
        ("commit", "First line."),
        ("git", "push", "origin", "agent/T-1"),
    ]
    assert "Fix the typo" in calls[1][1]
    assert result.pr_id == "42" and result.pr_url == "https://pr/42"
    assert result.summary == "Revised: First line.\nsecond"
    assert not (tmp_path / "ws" / "T-1").exists()


# ---- CI + merge --------------------------------------------------------------------


async def test_ci_status_and_merge(tmp_path, monkeypatch):
    assert await agent(tmp_path).get_ci_status("42", "agent/T-1") == CIStatus(state="success")
    a = agent(tmp_path, pipeline_id="7")
    builds = iter(
        [
            None,
            {"id": 9, "status": "inProgress", "_links": {"web": {"href": "https://b/9"}}},
            {"id": 9, "status": "completed", "result": "succeeded"},
            {"id": 9, "status": "completed", "result": "failed"},
        ]
    )

    async def latest(pipeline_id, branch):
        assert (pipeline_id, branch) == ("7", "agent/T-1")
        return next(builds)

    monkeypatch.setattr(a.ado, "get_latest_build", latest)
    assert await a.get_ci_status("42", "agent/T-1") == CIStatus(state="not_found")
    assert await a.get_ci_status("42", "agent/T-1") == CIStatus(
        state="running", build_id="9", url="https://b/9"
    )
    assert await a.get_ci_status("42", "agent/T-1") == CIStatus(
        state="success", build_id="9", url=None
    )
    assert await a.get_ci_status("42", "agent/T-1") == CIStatus(state="failed", build_id="9")

    async def complete(repo, pr_id):
        return {"status": "completed", "lastMergeCommit": {"commitId": "abc"}}

    monkeypatch.setattr(a.ado, "complete_pr", complete)
    assert await a.merge("42") == MergeResult(merged=True, commit_id="abc")

    async def still_open(repo, pr_id):
        return {"status": "active"}

    monkeypatch.setattr(a.ado, "complete_pr", still_open)
    assert await a.merge("42") == MergeResult(merged=False, commit_id=None)


# ---- the REAL _git: argv + cwd through a git stub on PATH --------------------
# The glue tests above replace ``_git`` itself, so nothing pinned what actually
# reaches ``create_subprocess_exec("git", …)`` — the clone / checkout / add /
# diff / commit / push argv and the cwd of each. Here only the Claude CLI and
# the PR step are faked; ``_git`` runs a ``/bin/sh`` stub found on PATH.

GIT_STUB = r"""#!/bin/sh
# One line per call: cwd and argv, unit-separated.
printf '%s' "$PWD" >> "$FAKE_GIT_LOG"
for a in "$@"; do printf '\036%s' "$a" >> "$FAKE_GIT_LOG"; done
printf '\n' >> "$FAKE_GIT_LOG"
case " $* " in
  *" $FAKE_GIT_FAIL "*)  # fail one subcommand on demand, with a long stderr tail
    printf 'fatal: ' >&2
    printf 'x%.0s' `seq 1 600` >&2  # 7 + 600 chars: the tail is exactly 500 x's
    exit 128 ;;
esac
case "$1" in
  clone) for a in "$@"; do last=$a; done; mkdir -p "$last" ;;  # the target dir must exist for the next cwd
  diff)
    case " $* " in
      *" --name-only "*) printf 'app/a.py\0tests/test_a.py\0' ;;
      *) printf 'diff --git a/app/a.py b/app/a.py\n+++ b/app/a.py\n+one\n+two\n' ;;
    esac ;;
esac
exit 0
"""
FORCE = "--force"


@pytest.fixture
def git_stub(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "git"
    script.write_text(GIT_STUB)
    script.chmod(0o755)
    log = tmp_path / "git.log"
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_GIT_LOG", str(log))
    monkeypatch.delenv("FAKE_GIT_FAIL", raising=False)
    return log


def git_calls(log: Path) -> list[tuple[str, list[str]]]:
    """(cwd, argv) per recorded call, in order."""
    rows = []
    for line in log.read_text().split("\n"):
        if line:
            cwd, *argv = line.split("\x1e")
            rows.append((cwd, argv))
    return rows


class _StubClaude:
    async def __call__(self, prompt, workspace):
        return mod._ClaudeOutcome(summary="First line.\nsecond", cost=0.2, num_turns=2)


class _StubPr:
    async def __call__(self, repo_name, branch, spec, summary):
        return "42", PR_URL


def real_git(tmp_path, monkeypatch):
    """run()/revise() with the REAL _git: preflight satisfied, Claude + PR faked."""
    a = agent(tmp_path)
    monkeypatch.setattr(mod.shutil, "which", lambda name: "/usr/bin/claude")
    monkeypatch.setattr(mod.settings, "claude_code_oauth_token", "tok")
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    a._run_claude = _StubClaude()
    a._open_pr = _StubPr()
    return a


def rel_calls(tmp_path, log: Path) -> list[tuple[str, list[str]]]:
    return [(Path(cwd).relative_to(tmp_path).as_posix(), argv) for cwd, argv in git_calls(log)]


async def test_git_stub_clone_runs_in_the_workspace_parent(tmp_path, git_stub):
    a = agent(tmp_path)
    workspace = Path(a.workspace_root) / "T-1"
    await a._prepare_workspace(workspace, CLONE, "Repo", "main")
    assert git_calls(git_stub) == [
        (
            str(tmp_path / "ws"),
            ["clone", "--branch", "main", "--single-branch", CLONE, str(workspace)],
        )
    ]
    assert workspace.is_dir()  # the stub's clone created it, as a real clone would


async def test_git_stub_stage_and_diff_runs_add_then_two_diffs(tmp_path, git_stub):
    a = agent(tmp_path)
    workspace = tmp_path / "ws" / "T-1"
    workspace.mkdir(parents=True)
    diff, lines, paths = await a._stage_and_diff(workspace)
    assert git_calls(git_stub) == [
        (str(workspace), ["add", "-A"]),
        (str(workspace), ["diff", "--cached"]),
        (str(workspace), ["diff", "--cached", "--name-only", "-z"]),
    ]
    assert (lines, paths) == (2, ["app/a.py", "tests/test_a.py"])
    assert diff.startswith("diff --git a/app/a.py b/app/a.py\n+++ b/app/a.py\n+one\n")


async def test_git_stub_commit_carries_the_agent_identity(tmp_path, git_stub):
    a = agent(tmp_path)
    workspace = tmp_path / "ws" / "T-1"
    workspace.mkdir(parents=True)
    await a._commit(workspace, "Add a health endpoint")
    assert git_calls(git_stub) == [
        (
            str(workspace),
            [
                "-c",
                "user.name=Delivery Coding Agent",
                "-c",
                "user.email=agent@delivery.local",
                "commit",
                "-m",
                "Add a health endpoint",
            ],
        )
    ]


async def test_run_through_the_real_git_pushes_the_branch_with_the_force_flag(
    tmp_path, git_stub, monkeypatch
):
    a = real_git(tmp_path, monkeypatch)
    out = await a.run(spec(), "agent/T-1")
    ws = tmp_path / "ws"
    assert rel_calls(tmp_path, git_stub) == [
        ("ws", ["clone", "--branch", "main", "--single-branch", CLONE, str(ws / "T-1")]),
        ("ws/T-1", ["checkout", "-b", "agent/T-1"]),
        ("ws/T-1", ["add", "-A"]),
        ("ws/T-1", ["diff", "--cached"]),
        ("ws/T-1", ["diff", "--cached", "--name-only", "-z"]),
        (
            "ws/T-1",
            [
                "-c",
                "user.name=Delivery Coding Agent",
                "-c",
                "user.email=agent@delivery.local",
                "commit",
                "-m",
                "First line.",
            ],
        ),
        ("ws/T-1", ["push", FORCE, "origin", "agent/T-1"]),
    ]
    assert (out.diff_lines, out.pr_id, out.branch_name) == (2, "42", "agent/T-1")
    assert not (ws / "T-1").exists()  # keep_workspace is off


async def test_revise_through_the_real_git_clones_the_branch_and_pushes_plain(
    tmp_path, git_stub, monkeypatch
):
    a = real_git(tmp_path, monkeypatch)
    prev = AgentRunResult(branch_name="agent/T-1", pr_id="42", pr_url=PR_URL)
    out = await a.revise(spec(), prev, "the test was missing")
    ws = tmp_path / "ws"
    calls = rel_calls(tmp_path, git_stub)
    assert calls[0] == (
        "ws",
        ["clone", "--branch", "agent/T-1", "--single-branch", CLONE, str(ws / "T-1")],
    )
    assert all(cwd == "ws/T-1" for cwd, _ in calls[1:])
    assert [argv[0] for _, argv in calls[1:]] == ["add", "diff", "diff", "-c", "push"]
    assert calls[-1] == ("ws/T-1", ["push", "origin", "agent/T-1"])  # plain: the PR's history stays
    assert not any("checkout" in argv for _, argv in calls)
    assert (out.pr_id, out.pr_url, out.summary) == ("42", PR_URL, "Revised: First line.\nsecond")


async def test_git_failure_names_the_first_three_args_and_keeps_the_stderr_tail(
    tmp_path, git_stub, monkeypatch
):
    monkeypatch.setenv("FAKE_GIT_FAIL", "push")
    a = real_git(tmp_path, monkeypatch)
    with pytest.raises(CodingAgentError) as exc:
        await a.run(spec(), "agent/T-1")
    assert (
        str(exc.value) == "git push " + FORCE + " origin failed: " + "x" * 500
    )  # the LAST 500 chars
    assert len(git_calls(git_stub)) == 7  # the failing push is the last of the seven calls
