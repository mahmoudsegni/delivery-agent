#!/usr/bin/env bash
# Self-host quickscript (README roadmap): clone → running demo in one command.
#
#   ./install.sh            # settings file from backend/.env.example when missing
#                           # (DEMO_MODE=true, no LLM key needed), then compose up
#   ./install.sh --dry-run  # print every step, change nothing
#   ./install.sh --help
#
# Reads no secrets and prints none. The only write is the repo-root settings file,
# and only when there is none; the first boot runs the migrations and seeds the
# demo team (the `init` service in docker-compose.yml).
set -euo pipefail
cd "$(dirname "$0")"
ENV_FILE=.env

DRY_RUN=false
for arg in "$@"; do
  case "$arg" in
    --dry-run|-n) DRY_RUN=true ;;
    -h|--help) sed -n '2,9p' "$0"; exit 0 ;;
    *) echo "unknown option: $arg (try --help)" >&2; exit 2 ;;
  esac
done

step() { echo "→ $*"; }
run() { if $DRY_RUN; then echo "   (dry run) $*"; else "$@"; fi; }
env_or() { local v; v=$(grep -E "^$1=" "$ENV_FILE" 2>/dev/null | tail -1 | cut -d= -f2-); echo "${v:-$2}"; }

command -v docker >/dev/null && docker compose version >/dev/null 2>&1 || {
  echo "docker and compose v2 are required — https://docs.docker.com/compose/install/" >&2
  exit 1
}

if [[ -f "$ENV_FILE" ]]; then
  step "$ENV_FILE already exists — left as it is"
else
  step "writing $ENV_FILE from backend/.env.example with DEMO_MODE=true (recorded responses, no LLM key)"
  if $DRY_RUN; then
    echo "   (dry run) cp backend/.env.example $ENV_FILE; DEMO_MODE=false → true in it"
  else
    cp backend/.env.example "$ENV_FILE"
    sed -i 's/^DEMO_MODE=false$/DEMO_MODE=true/' "$ENV_FILE"
  fi
fi

step "docker compose up -d — the first boot builds the images, runs the migrations and seeds the demo team (a minute or two)"
run docker compose up -d

echo
echo "Web UI:     http://localhost:$(env_or WEB_PORT 3002)"
echo "API docs:   http://localhost:$(env_or API_PORT 8002)/docs"
echo "Next:       add GROQ_API_KEY to $ENV_FILE for live LLM features (or keep DEMO_MODE=true),"
echo "            then docker compose up -d again — README § Quickstart for Telegram / Slack / Webex"
