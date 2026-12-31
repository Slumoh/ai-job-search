#!/usr/bin/env bash
# Hermes cron pre-check gate: wake the CV/cover-letter tailor agent only when work is ready.
set -euo pipefail

HERMES_HOME="${HERMES_HOME:-/opt/data}"
export JOBSEARCH_HOME="$HERMES_HOME/jobsearch"
export JOBSEARCH_CONFIG_DIR="$JOBSEARCH_HOME/config"

exec "$HERMES_HOME/venvs/jobsearch/bin/jobsearch" gate --stage tailor
