#!/usr/bin/env bash
# Idempotent sync/update wrapper: refreshes the isolated venv, scripts, and
# skills without overwriting profile.yaml, configs, or the SQLite database.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

exec "$SCRIPT_DIR/install.sh" --sync "$@"
