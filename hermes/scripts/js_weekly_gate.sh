#!/usr/bin/env bash
# Hermes cron pre-check gate: generate the weekly report, then wake the weekly ops review.
set -euo pipefail

HERMES_HOME="${HERMES_HOME:-/opt/data}"
export JOBSEARCH_HOME="$HERMES_HOME/jobsearch"
export JOBSEARCH_CONFIG_DIR="$JOBSEARCH_HOME/config"
BIN="$HERMES_HOME/venvs/jobsearch/bin/jobsearch"

# Pre-generate the weekly report first so review_get_weekly always has fresh files
# when the Sunday review wakes.
"$BIN" weekly-report --quiet
export JOBSEARCH_WEEKLY_PREGENERATED=1
exec "$BIN" gate --stage weekly
