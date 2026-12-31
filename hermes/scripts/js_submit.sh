#!/usr/bin/env bash
# Hermes cron (no_agent): staged-autonomy submission worker.
# Honours pipeline.yaml autonomy.dry_run (fail-closed to --dry-run if config cannot be read).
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

DRY_RUN_FLAG="--dry-run"
if "$HERMES_HOME/venvs/jobsearch/bin/python" - <<'PY'
import os
import sys
from pathlib import Path

try:
    import yaml
    cfg = yaml.safe_load(
        (Path(os.environ["JOBSEARCH_CONFIG_DIR"]) / "pipeline.yaml").read_text(encoding="utf-8")
    ) or {}
    dry = bool((cfg.get("autonomy") or {}).get("dry_run", True))
except Exception:
    dry = True
sys.exit(0 if dry else 1)
PY
then
  DRY_RUN_FLAG="--dry-run"
else
  DRY_RUN_FLAG="--live"
fi

exec "$HERMES_HOME/venvs/jobsearch/bin/jobsearch" submit --limit 2 "${DRY_RUN_FLAG}" --quiet
