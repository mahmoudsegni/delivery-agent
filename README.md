# Delivery Agent

**An AI delivery manager for on-prem teams.** It reads your Azure DevOps / TFS
backlog, drafts sprint plans, collects async standups over Telegram, watches
for blockers and scope creep, drafts a recovery cut when a sprint is slipping,
and assesses release readiness — then hands every decision to a human for
approval before touching anything.

[![CI](https://github.com/mahmoudsegni/delivery-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/mahmoudsegni/delivery-agent/actions/workflows/ci.yml)
[![License: All rights reserved](https://img.shields.io/badge/License-All_Rights_Reserved-red.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.12+-blue)](backend/pyproject.toml)
[![React](https://img.shields.io/badge/react-18%2B-61dafb)](frontend/package.json)

## Why this exists

Off-the-shelf delivery tools stop at dashboards. LLM agents that write to your
tracker stop at "just let it". Delivery Agent sits in between: **the agent
proposes, a human approves, the tracker stays the source of truth.** It was
built for an on-prem Azure DevOps Server (TFS) environment where the backlog
can't leave the network and the bot has to reach devs where they actually are —
Telegram.

## What it does

- **Sprint drafting** — ingests the synced backlog, groups work into coherent
  sprint proposals with rationale, capacity-checked against the team's real
  availability (`features/proposals`, `features/capacity`) — dated time off
  prorates it, and a public holiday is one entry (Team time off on the Capacity
  rail), one row per member
- **Backlog drafts** — an item with no description gets an LLM-drafted
  description + acceptance criteria as a proposal; approving writes them to the
  item (and to GitHub / Jira / Linear when push is on), never over a description
  someone typed meanwhile (`features/backlog`, `features/proposals`)
- **Async standups over Telegram** — the bot asks, devs answer in chat,
  digests land in the team channel; on days the team does meet, paste the
  call notes and each member confirms the pre-filled draft with ✅;
  approve or reject proposals from chat: /decisions lists them,
  /approve|/reject decides; a member with time-off today is not asked, and a day everyone is out
  opens no round (`features/standup`)
- **Blocker & risk detection** — cross-references task state, history and
  standup answers to flag slipping work before it slips (`features/delivery`,
  `features/stream`)
- **Release readiness scoring** — a confidence model over live task state,
  not replayed history (see `backend/tests/test_burndown.py` for why that
  distinction matters) (`features/portfolio`, `backend/app/services/confidence_service.py`)
- **Code review proposals** — PR triage summaries drafted for the reviewer, and
  the agent's diff graded against the spec's acceptance criteria (✓ / ✗ / ? with
  a line of why) on the PR card, never auto-merged (`features/prs`)
- **Review-aging split** — median decision wait for agent vs human proposals,
  with a >24h pending warning in the Decision Queue (the 2026 industry
  benchmark story: agent work stalls in human review — measured on our own
  queue) (`features/command`)
- **Conversational Q&A** — "what slipped this sprint?", "who's blocked?" over
  the live workspace (`features/ask`)

## Demo

**[1-minute video](https://github.com/mahmoudsegni/delivery-agent/releases/download/v0.2.0/delivery-agent-demo.mp4)** — the whole product in one loop: the agent drafts a sprint and ships code end-to-end, every action lands as a proposal, and nothing touches your tracker until you click Approve. Works with Azure DevOps / TFS, Jira, GitHub, Linear and GitLab.

## Screenshots

**Command Center** — portfolio confidence, stream health, and the decision queue
where every agent escalation lands for a human call:

![Command Center](docs/screenshots/command-center.png)

**Kanban board** — synced work items with per-person capacity bars (red = over-allocated):

![Kanban board](docs/screenshots/kanban.png)

**Agent proposals** — the approval gate: agent reasoning, confidence, and the exact
change it wants to make. Nothing is executed until a human clicks Approve:

![Agent proposals](docs/screenshots/proposals.png)

## How it works

```
 ┌────────────┐     ┌─────────────┐     ┌──────────────┐     ┌────────────┐
 │ Azure      │────▶│  Sync       │────▶│ Agent core   │────▶│ Proposals  │
 │ DevOps/TFS │◀────│  workers    │     │ (LLM, tool   │     │ (drafts +  │
 │  on-prem   │ app.│  (Celery)   │     │  calling)    │     │  rationale)│
 └────────────┘     └─────────────┘     └──────┬───────┘     └─────┬──────┘
                        ▲                     │     ┌──────────────┤
                        │                     ▼     ▼              ▼
                   ┌────┴─────┐        ┌──────────────┐    ┌────────────┐
                   │PostgreSQL│        │ Approval gate│    │  Telegram  │
                   │  Redis   │        │  (human in   │    │    bot     │
                   └──────────┘        │   the loop)  │    └────────────┘
                                       └──────────────┘
```

Every mutating action is a **proposal** until a human approves it in the web
UI — sprint drafts, backlog edits, standup digests. The agent cannot write to
the tracker or message the team on its own. That invariant is the product.

## Quickstart

```bash
git clone https://github.com/mahmoudsegni/delivery-agent.git
cd delivery-agent
./install.sh           # writes .env in demo mode when missing, then:
docker compose up -d   # first boot: migrations + fictional demo team (DB empty only)
# Web UI:      http://localhost:3002   (set WEB_PORT in .env to change)
# API docs:    http://localhost:8002/docs   (FastAPI OpenAPI; API_PORT)
```

Beat schedules fire in `BEAT_TIMEZONE` (IANA, default `UTC`) — set
`BEAT_TIMEZONE=Asia/Riyadh` and `0 9 * * *` means nine in Riyadh. The brief,
confidence snapshots and scheduled standups are dated in that zone too.

Reset the demo data anytime: `docker compose exec backend python -m app.seed`.

If the scheduler dies, `docker compose ps` shows the backend `unhealthy` — `/api/v1/health` says `scheduler.ok: false` — and the Command Center says so in an amber banner.

No Azure DevOps instance required — the seed loads the fictional **Northwind
Dynamics** retail team with two sprints of realistic history. Real sync is
opt-in via `TFS_URL` / `TFS_PAT` (see [TFS-SYNC.md](TFS-SYNC.md)).

All settings live in the repo-root `.env` (copy [`backend/.env.example`](backend/.env.example)
and strip the `backend/` path — every name matches `backend/app/config.py`).
LLM features need `GROQ_API_KEY` (Groq, `GROQ_MODEL` default `openai/gpt-oss-120b`),
or set `DEMO_MODE=true` to replay recorded responses with zero keys; the
approval UI, board, and analytics work without one.

## Stack

| Layer | Tech |
|---|---|
| Backend | FastAPI · SQLAlchemy 2 (async) · Alembic · Celery (worker + beat) · PostgreSQL · Redis |
| Frontend | React 18 · TypeScript · Vite · Tailwind |
| Bot | Telegram (aiogram) — standups, digests, approvals · Slack (brief, standup digest, watchdog DMs, standup Q&A in DM, the read commands, /decisions with Approve/Deny buttons — Deny asks for a reason — plus /skip, /off, /ask, /reset) + Webex (brief, standup digest, DMs, standup Q&A in DM, read commands, /approve / /reject, /skip, /off, /ask, /reset) |
| Sync | Azure DevOps Server / TFS REST API, offline-tolerant |
| Agent | LLM with tool calling, deterministic fallbacks when offline |

## Project layout

```
backend/
  app/
    services/        # domain logic: sprints, confidence, capacity, standup
    integrations/    # TFS provider + provider-agnostic task interface
    agent/           # LLM tool definitions, prompts, approval-gated actions
    api/             # FastAPI routers
  alembic/           # migrations, each with its "why" in the docstring
  tests/
frontend/src/
  features/          # one dir per feature: board, standup, proposals, …
scripts/             # TFS seed/sync tooling (tfs-pull, tfs-dump, tfs-load)
TFS-SYNC.md          # how on-prem sync works, and its limits
```

## Engineering notes

Things in here that were learned the hard way:

- **Live vs. replayed burndown** — confidence must be computed from live task
  state, never from the replayed series, or scores silently become functions
  of yesterday's score. Guarded by source-level regression tests.
- **Capacity defaults are a product decision** — the default hours-per-sprint
  migration ([016](backend/alembic/versions/016_capacity_default_60.py))
  documents why 40h made the demo team look broken.
- **Offline-first sync** — the TFS puller tolerates the on-prem server being
  unreachable for days and reconciles on reconnect; nothing in the UI blocks
  on the tracker.

## Integrations

The tracker is a plugin (`backend/app/integrations/task_provider.py` defines the
contract; `factory.py` picks the implementation from `INTEGRATION_PROVIDER`):

| Provider | Status | Notes |
|---|---|---|
| `mock` | ✅ built | Demo data, zero config |
| `dump` | ✅ built | Offline replay of a TFS capture — same mapping, no network |
| `tfs` | ✅ read + write | Azure DevOps Server / TFS, on-prem auth, area & iteration paths; writes = json-patch work-item POST/PATCH, iteration by leaf name (PUSH_ENABLED) |
| `github` | ✅ built | GitHub Issues; board columns via `board:*` labels, sprints = milestones |
| `jira` | ✅ read + write | REST v3, status categories + review override, fixVersion = sprint; writes = fields PUT + transitions (PUSH_ENABLED), 410 → POST /search/jql |
| `linear` | ✅ read + write | GraphQL API, state types + review override, cycle = sprint, estimate = story points; writes = issueCreate/issueUpdate via resolved team + workflow state (PUSH_ENABLED) |
| `gitlab` | ✅ read + write | Issues (REST v4, gitlab.com or self-managed); board columns via `board:*` labels, sprints = milestones with real start/due dates, `weight` = story points; writes = issue POST/PUT with recomputed labels, `state_event` for done, milestone by title (PUSH_ENABLED) |

Adding one is implementing 5 async methods + 2 optional ones; `github_task_provider.py`
(~300 lines) is the reference. All providers honor `PUSH_ENABLED=false` as a hard
write-refusal at the provider level.

Under compose, provider settings are read from the repo-root `.env` like
everything else — the shared `x-backend-env` anchor in `docker-compose.yml`
passes them to every backend service, and `tests/test_env_drift.py` keeps that
list complete.

Optional instant sync on webhook: GitHub (`X-Hub-Signature-256`), Jira
(`X-Hub-Signature`) and Linear (`Linear-Signature`) each POST to
`/api/v1/webhooks/<provider>`, verified as an HMAC-SHA256 of the raw body
with that provider's `*_WEBHOOK_SECRET`, and answered by scheduling the same
backlog sync the periodic pull runs. No payload is parsed.

Azure DevOps signs nothing, so its service hook carries a shared secret
instead: `TFS_WEBHOOK_SECRET` goes in the subscription's `X-DevOps-Secret`
header (Web Hooks → HTTP headers) or in its basic-auth password, and the
event POSTs to `/api/v1/webhooks/azure-devops`. Subscribe to *Work item
created* and *Work item updated* with an Area Path filter matching
`TFS_AREA_PATH` and *Resource details to send: None* — a bulk edit fires one
event per item and each schedules a sync. ADO needs an HTTPS URL it can reach,
and its docs say web hooks cannot target loopback or special-range addresses.

GitLab is the fourth: Settings → Webhooks → *Issues events*, POSTing to
`/api/v1/webhooks/gitlab` with `GITLAB_WEBHOOK_SECRET` set to the webhook's
**secret token** (compared against `X-Gitlab-Token`, the ADO shape) or — what
GitLab recommends for new webhooks — its **signing token** (`whsec_…`), which
switches the route to the Standard-Webhooks `webhook-signature` HMAC over
`webhook-id`, `webhook-timestamp` and the body. A label or milestone change is
an issue edit and fires one event per issue; each schedules a sync.

Weekly sprint report (`SPRINT_REPORT_CRON`, off until set): the week's numbers — done this
week vs last, agent-merged share, review aging, blockers, waiting-on-you — pushed to the
brief's targets on the last working day, deterministic (no LLM) and silent on an empty week
(nothing done, nothing stuck, nothing waiting on anyone). The same text on demand: `/report`
in chat, `sprint_report()` over MCP.

Chat transports: Telegram = standups + commands; Slack = morning brief + approved
standup digest + watchdog DMs + standup questions answered right in the DM + inbound
read commands (`/help … /usage`, `/status … /decisions`: one slash command per read,
or one `/da` command with the read as its text) — `/decisions` with Approve / Deny
buttons (Deny asks for a reason) — and `/skip`, `/off`, `/ask` and `/reset` (an `/ask` answer
lands a moment later, when the worker replaces its holding line)
(`POST /api/v1/webhooks/slack`, signed with `SLACK_SIGNING_SECRET`); Webex = morning
brief + standup digest + DMs + standup questions answered right in the DM + every
command inbound but `/start` (`/help … /usage`,
`/decisions`, `/approve` / `/reject`, `/skip`, `/off`, `/ask` — its answer lands a moment
later in the same room — and `/reset`) via `POST /api/v1/webhooks/webex`, which
needs a reachable `APP_PUBLIC_URL`
(`SLACK_*` / `WEBEX_*`, fail-closed until `*_LIVE=true`; `WEBEX_REDIRECT_TO` /
`SLACK_REDIRECT_TO` is test mode — every DM goes to that one address, labelled with
who it was meant for, and nothing else is sent).

### MCP server

The backend exposes a read-only [Model Context Protocol](https://modelcontextprotocol.io)
endpoint at `POST /mcp` (Streamable HTTP) — ask Claude, Cursor or any MCP client
about the sprint instead of opening the dashboard:

```
claude mcp add --transport http delivery-agent http://localhost:8002/mcp
```

Eleven tools, all thin reads over the same services the REST API uses:
`delivery_snapshot` (stream health, confidence trend, active sprint, latest
standup, pending proposals — one call), `backlog`, `sprints`, `forecast`
(Monte Carlo completion odds), `grooming` (backlog hygiene: stale, unestimated,
unassigned, duplicate titles, unrefined — no description,
autopilot-skipped — the autopilot's triage passed on them),
`flow` (cycle time, throughput, stage waits), `review_aging` (how long
decisions sit, agent vs human), `decisions` (what is waiting on a human
right now, escalations first — so the agent can nudge you), `blockers`
(what is stuck right now — same facts as `/blockers`), `capacity`
(per-member load vs hours for the active sprint — same rows as `/team`) and
`sprint_report` (the weekly report's text plus its numbers — same text as `/report`).
No writes, no LLM key needed. With `PASSCODE` set, set `MCP_TOKEN` too and
add the header:
`claude mcp add --transport http --header "Authorization: Bearer <MCP_TOKEN>" delivery-agent https://<host>/mcp`.

## Roadmap

- [x] GitHub Issues provider (dogfooded on this repo's own issues)
- [x] Jira + Linear providers (see Integrations above)
- [x] Read-only MCP server at `/mcp` (Claude/Cursor: snapshot, backlog, sprints, forecast)
- [ ] MCP write surface behind the human gate — `propose_*` tools open proposals; nothing approves (#194)
- [x] Slack adapter alongside Telegram — morning brief + watchdog DMs + standup Q&A in DM; inbound: `/decisions` with Approve / Deny buttons
- [x] Weekly sprint report to the brief's targets (`SPRINT_REPORT_CRON` — numbers only, no LLM)
- [x] Demo mode with pre-recorded agent sessions (no LLM key needed)
- [x] Self-host quickscript (`./install.sh` — demo-mode `.env` on first run, `--dry-run` prints the plan)
- [ ] Helm chart (when a Kubernetes user asks)

## Contributing & license

See [CONTRIBUTING.md](CONTRIBUTING.md) — keep sample data fictional, keep the
approval-gate invariant. Source-available; all rights reserved (see LICENSE).
