#!/usr/bin/env bash
# Hermes cron (no_agent): alert ONLY when DB is stale/broken or source health is degraded.
# Prints nothing to stdout when healthy.
set -euo pipefail

HERMES_HOME="${HERMES_HOME:-/opt/data}"
export JOBSEARCH_HOME="$HERMES_HOME/jobsearch"
export JOBSEARCH_CONFIG_DIR="$JOBSEARCH_HOME/config"

exec "$HERMES_HOME/venvs/jobsearch/bin/jobsearch" watchdog
