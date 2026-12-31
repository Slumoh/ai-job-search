#!/usr/bin/env bash
# Hermes cron (no_agent): deterministic render + mechanical QA (PDF/DOCX/pdftotext/cliche checks).
# Intentionally only renders/QA (never creates tailoring plans) to avoid racing the LLM tailor job.
set -euo pipefail

HERMES_HOME="${HERMES_HOME:-/opt/data}"
export JOBSEARCH_HOME="$HERMES_HOME/jobsearch"
export JOBSEARCH_CONFIG_DIR="$JOBSEARCH_HOME/config"

exec "$HERMES_HOME/venvs/jobsearch/bin/jobsearch" render-qa --limit 5 --quiet
