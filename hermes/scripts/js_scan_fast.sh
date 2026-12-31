#!/usr/bin/env bash
# Hermes cron (no_agent): fast zero-token source scan (ATS APIs, freehire, remote feeds).
set -euo pipefail

HERMES_HOME="${HERMES_HOME:-/opt/data}"
export JOBSEARCH_HOME="$HERMES_HOME/jobsearch"
export JOBSEARCH_CONFIG_DIR="$JOBSEARCH_HOME/config"

exec "$HERMES_HOME/venvs/jobsearch/bin/jobsearch" scan --tier fast --quiet
