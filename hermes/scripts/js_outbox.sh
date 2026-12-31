#!/usr/bin/env bash
# Hermes cron (no_agent): print formatted outbox notifications verbatim for Telegram delivery.
# Empty stdout is a silent tick (no message sent).
set -euo pipefail

HERMES_HOME="${HERMES_HOME:-/opt/data}"
export JOBSEARCH_HOME="$HERMES_HOME/jobsearch"
export JOBSEARCH_CONFIG_DIR="$JOBSEARCH_HOME/config"

exec "$HERMES_HOME/venvs/jobsearch/bin/jobsearch" outbox --limit 20
