#!/usr/bin/env bash
# Hermes cron (no_agent): enqueue due outreach follow-up reminders (silent on success).
set -euo pipefail

HERMES_HOME="${HERMES_HOME:-/opt/data}"
export JOBSEARCH_HOME="$HERMES_HOME/jobsearch"
export JOBSEARCH_CONFIG_DIR="$JOBSEARCH_HOME/config"

if [ -f "$JOBSEARCH_HOME/.env" ]; then
  set -a
  # shellcheck disable=SC1091
  . "$JOBSEARCH_HOME/.env"
  set +a
fi

exec "$HERMES_HOME/venvs/jobsearch/bin/jobsearch" outreach-remind --quiet
