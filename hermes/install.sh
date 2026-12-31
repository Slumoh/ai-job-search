#!/usr/bin/env bash
# Idempotent installer for the NousResearch Hermes Agent + jobsearch bundle.
#
# What it does:
#   - creates runtime directories under --hermes-home (default /opt/data)
#   - copies example configs WITHOUT overwriting existing profile.yaml or DB
#   - copies Hermes skills and no_agent/gate cron scripts
#   - builds/updates an isolated venv at <hermes-home>/venvs/jobsearch
#   - validates configs, manifest, skills, and scripts
#   - summarizes the cron manifest (use --apply-cron; never manual copy/paste commands)
#   - with --apply-cron/--sync: creates missing jobs and reconciles existing
#     jobs.json entries (schedule, prompt, skills, deliver, script, catch_up,
#     enabled_toolsets)
#
# Usage:
#   bash install.sh [--hermes-home /opt/data] [--jobsearch-src /path/to/jobsearch]
#                   [--dry-run] [--sync] [--skip-venv] [--apply-cron]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HERMES_HOME="/opt/data"
JOBSEARCH_SRC="${JOBSEARCH_SRC:-}"
DRY_RUN=0
SYNC=0
SKIP_VENV=0
APPLY_CRON=0
BASE_PYTHON="${PYTHON:-}"

usage() {
  cat <<'EOF'
Usage: install.sh [OPTIONS]

Options:
  --hermes-home DIR     Hermes data directory (default: /opt/data)
  --jobsearch-src DIR   Path to the jobsearch Python package source
  --python PATH         Base Python interpreter for venv creation (default: python3)
  --dry-run             Copy files and validate, but skip venv/pip/DB initialization
  --sync                Sync/upgrade an existing installation (same behavior, clearer log)
  --skip-venv           Skip venv creation and pip install
  --apply-cron          Required path for cron setup: create missing jobs and
                        reconcile existing jobs.json entries from the manifest
                        (parsed schedule dict, prompt, skills, deliver, script,
                        catch_up, enabled_toolsets, model/provider/reasoning)
  -h, --help            Show this help
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --hermes-home)
      [ $# -ge 2 ] || { echo "--hermes-home requires a value" >&2; exit 2; }
      HERMES_HOME="$2"; shift 2 ;;
    --hermes-home=*)
      HERMES_HOME="${1#*=}"; shift ;;
    --jobsearch-src)
      [ $# -ge 2 ] || { echo "--jobsearch-src requires a value" >&2; exit 2; }
      JOBSEARCH_SRC="$2"; shift 2 ;;
    --jobsearch-src=*)
      JOBSEARCH_SRC="${1#*=}"; shift ;;
    --python)
      [ $# -ge 2 ] || { echo "--python requires a value" >&2; exit 2; }
      BASE_PYTHON="$2"; shift 2 ;;
    --dry-run)
      DRY_RUN=1; shift ;;
    --sync|--upgrade)
      SYNC=1; shift ;;
    --skip-venv)
      SKIP_VENV=1; shift ;;
    --apply-cron)
      APPLY_CRON=1; shift ;;
    -h|--help)
      usage; exit 0 ;;
    *)
      echo "Unknown argument: $1" >&2
      usage >&2
      exit 2 ;;
  esac
done

# Normalize (strip trailing slash except root).
if [ "$HERMES_HOME" != "/" ]; then
  HERMES_HOME="${HERMES_HOME%/}"
fi
if [ -z "$HERMES_HOME" ]; then
  HERMES_HOME="/"
fi

# Sync/update runs also reconcile managed cron jobs (safe + idempotent).
if [ "$SYNC" -eq 1 ]; then
  APPLY_CRON=1
fi

# Locate jobsearch source. In the repo this is hermes/../jobsearch; in the
# Docker image it is baked at /opt/jobsearch-src; bind mounts can override.
if [ -z "$JOBSEARCH_SRC" ]; then
  for candidate in "$SCRIPT_DIR/../jobsearch" "/opt/jobsearch-src" "${HERMES_HOME%/}/jobsearch-src"; do
    if [ -f "$candidate/pyproject.toml" ] && [ -d "$candidate/src/jobsearch" ]; then
      JOBSEARCH_SRC="$candidate"
      break
    fi
  done
fi
if [ -z "$JOBSEARCH_SRC" ] || [ ! -f "$JOBSEARCH_SRC/pyproject.toml" ] || [ ! -d "$JOBSEARCH_SRC/src/jobsearch" ]; then
  echo "ERROR: could not locate jobsearch source (need pyproject.toml and src/jobsearch)." >&2
  echo "Pass --jobsearch-src /path/to/jobsearch." >&2
  exit 1
fi
JOBSEARCH_SRC="$(cd "$JOBSEARCH_SRC" && pwd)"

JS_HOME="$HERMES_HOME/jobsearch"
JS_CONFIG="$JS_HOME/config"
VENV_DIR="$HERMES_HOME/venvs/jobsearch"
VENV_PY="$VENV_DIR/bin/python"
VENV_BIN="$VENV_DIR/bin/jobsearch"

log() { printf '[jobsearch-install] %s\n' "$*"; }

log "Hermes home: $HERMES_HOME"
log "Jobsearch source: $JOBSEARCH_SRC"
if [ "$DRY_RUN" -eq 1 ]; then
  log "Mode: DRY-RUN (copying files + validating; skipping venv/pip build and DB init)"
fi
if [ "$SYNC" -eq 1 ]; then
  log "Mode: SYNC"
fi

mkdir -p \
  "$HERMES_HOME/skills" \
  "$HERMES_HOME/scripts" \
  "$HERMES_HOME/cron" \
  "$JS_HOME/config" \
  "$JS_HOME/state" \
  "$JS_HOME/artifacts" \
  "$JS_HOME/reports/weekly" \
  "$JS_HOME/logs" \
  "$JS_HOME/backups"

# --- Copy example configs without overwriting existing profile/DB ---
copied_configs=()
kept_configs=()
for name in pipeline.yaml sources.yaml rubric.yaml profile.example.yaml; do
  src="$JOBSEARCH_SRC/config/$name"
  dst="$JS_CONFIG/$name"
  if [ -f "$src" ]; then
    if [ -f "$dst" ]; then
      kept_configs+=("$name")
    else
      cp "$src" "$dst"
      copied_configs+=("$name")
    fi
  fi
done
log "Configs copied: ${copied_configs[*]:-none}; kept existing: ${kept_configs[*]:-none}"
if [ -f "$JS_CONFIG/profile.yaml" ]; then
  log "Keeping existing profile.yaml (never overwritten)"
else
  log "profile.yaml not present; copy profile.example.yaml and fill in your real details"
fi
if [ -f "$JS_HOME/state/jobsearch.db" ]; then
  log "Keeping existing SQLite database (never overwritten)"
fi

cp "$SCRIPT_DIR/config.snippet.yaml" "$JS_CONFIG/hermes-config.snippet.yaml"
cp "$SCRIPT_DIR/cron_manifest.json" "$JS_HOME/cron_manifest.json"
if [ -f "$HERMES_HOME/config.yaml" ]; then
  log "Existing $HERMES_HOME/config.yaml left untouched; merge $JS_CONFIG/hermes-config.snippet.yaml into it"
else
  log "No $HERMES_HOME/config.yaml yet; use $JS_CONFIG/hermes-config.snippet.yaml as the jobsearch fragment"
fi

# --- Copy Hermes skills ---
for skill_dir in "$SCRIPT_DIR"/skills/*/; do
  [ -d "$skill_dir" ] || continue
  [ -f "$skill_dir/SKILL.md" ] || continue
  skill_name="$(basename "$skill_dir")"
  mkdir -p "$HERMES_HOME/skills/$skill_name"
  cp "$skill_dir/SKILL.md" "$HERMES_HOME/skills/$skill_name/SKILL.md"
done
log "Skills installed to $HERMES_HOME/skills"

# --- Copy Hermes cron scripts (executable) ---
for script in "$SCRIPT_DIR"/scripts/js_*.sh; do
  [ -f "$script" ] || continue
  install -m 0755 "$script" "$HERMES_HOME/scripts/$(basename "$script")"
done
log "Cron scripts installed to $HERMES_HOME/scripts"

# --- Build/update isolated venv ---
if [ "$DRY_RUN" -eq 0 ] && [ "$SKIP_VENV" -eq 0 ]; then
  if [ -z "$BASE_PYTHON" ]; then
    for candidate in python3 "$JOBSEARCH_SRC/.venv/bin/python" python3.13 python3.12 python3.11 python; do
      if command -v "$candidate" >/dev/null 2>&1 && "$candidate" -c "import venv, ensurepip" >/dev/null 2>&1; then
        BASE_PYTHON="$candidate"
        break
      fi
    done
  fi
  if [ -z "$BASE_PYTHON" ]; then
    echo "ERROR: no Python interpreter with venv+ensurepip found; pass --python PATH" >&2
    exit 1
  fi
  # Install with optional extras so Playwright (Tier 2 prefill) and pypdf (PDF QA)
  # are present. If the extras cannot be resolved (e.g. offline mirror), fall
  # back cleanly to the base package and warn loudly about degraded features.
  pip_install_jobsearch() {
    local mode="$1"  # fresh | upgrade
    local spec="$JOBSEARCH_SRC[browser,pdf]"
    if [ "$mode" = "fresh" ]; then
      if "$VENV_PY" -m pip install --disable-pip-version-check --quiet "$spec"; then
        log "Installed jobsearch[browser,pdf] into $VENV_DIR"
        return 0
      fi
    else
      if "$VENV_PY" -m pip install --disable-pip-version-check --quiet --upgrade "$spec"; then
        log "Upgraded jobsearch[browser,pdf] in $VENV_DIR"
        return 0
      fi
    fi
    log "WARN: pip install '$spec' failed (offline or optional dependency unavailable); falling back to base jobsearch. Live Playwright prefill and PDF QA may be degraded."
    if [ "$mode" = "fresh" ]; then
      "$VENV_PY" -m pip install --disable-pip-version-check --quiet "$JOBSEARCH_SRC"
    else
      "$VENV_PY" -m pip install --disable-pip-version-check --quiet --upgrade "$JOBSEARCH_SRC"
    fi
  }

  if [ ! -x "$VENV_PY" ] || ! "$VENV_PY" -m pip --version >/dev/null 2>&1; then
    log "Creating isolated venv at $VENV_DIR (base: $BASE_PYTHON)"
    rm -rf "$VENV_DIR"
    "$BASE_PYTHON" -m venv "$VENV_DIR"
    "$VENV_PY" -m pip install --disable-pip-version-check --quiet --upgrade pip
    pip_install_jobsearch fresh
  else
    log "Updating isolated venv at $VENV_DIR"
    pip_install_jobsearch upgrade
    # Force-refresh package files even when the version string is unchanged.
    "$VENV_PY" -m pip install --disable-pip-version-check --quiet --force-reinstall --no-deps "$JOBSEARCH_SRC"
  fi
  # Initialize DB/directories idempotently (never overwrites configs/profile/DB).
  JOBSEARCH_HOME="$JS_HOME" JOBSEARCH_CONFIG_DIR="$JS_CONFIG" "$VENV_BIN" init >/dev/null
  log "Isolated jobsearch venv ready: $VENV_BIN"
else
  log "Skipping venv build/init (dry-run, --skip-venv, or sync dry-run)"
fi

# --- Pick a Python interpreter that can validate YAML/JSON ---
VALIDATOR_PY=""
for candidate in \
  "$VENV_PY" \
  "$JOBSEARCH_SRC/.venv/bin/python" \
  "$(command -v python3 2>/dev/null || true)" \
  "$(command -v python 2>/dev/null || true)"; do
  [ -n "$candidate" ] || continue
  if [ -x "$candidate" ]; then
    VALIDATOR_PY="$candidate"
    break
  fi
done
if [ -z "$VALIDATOR_PY" ]; then
  echo "ERROR: no Python interpreter found for config validation" >&2
  exit 1
fi

# --- Validate configs, manifest, skills, scripts ---
"$VALIDATOR_PY" - "$JS_CONFIG" "$JS_HOME/cron_manifest.json" "$HERMES_HOME/skills" "$HERMES_HOME/scripts" "$JOBSEARCH_SRC" <<'PY'
import json
import sys
from pathlib import Path

config_dir = Path(sys.argv[1])
manifest_path = Path(sys.argv[2])
skills_dir = Path(sys.argv[3])
scripts_dir = Path(sys.argv[4])
src_dir = Path(sys.argv[5])

try:
    import yaml
except Exception as exc:  # pragma: no cover
    yaml = None
    print(f"WARN: PyYAML not available in validator interpreter ({exc}); skipping deep YAML validation")

errors = []
for name in ("pipeline.yaml", "sources.yaml", "rubric.yaml", "profile.example.yaml"):
    path = config_dir / name
    if not path.exists():
        errors.append(f"missing config: {path}")
        continue
    if yaml is not None:
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not data:
                errors.append(f"config is not a non-empty mapping: {name}")
        except Exception as exc:
            errors.append(f"invalid YAML {name}: {exc}")

if yaml is not None and (config_dir / "pipeline.yaml").exists():
    try:
        pipeline = yaml.safe_load((config_dir / "pipeline.yaml").read_text(encoding="utf-8")) or {}
        for section in ("autonomy", "budgets", "notifications"):
            if not isinstance(pipeline.get(section), dict):
                errors.append(f"pipeline.yaml missing section: {section}")
        autonomy = pipeline.get("autonomy") or {}
        if autonomy.get("mode") not in ("draft_only", "approval_required", "auto_apply_safe_tier"):
            errors.append("pipeline.yaml autonomy.mode invalid")
        if "dry_run" not in autonomy:
            errors.append("pipeline.yaml autonomy.dry_run missing")
        budgets = pipeline.get("budgets") or {}
        for key in ("t2_batch_size", "tailor_batch_size"):
            if key in budgets:
                try:
                    if int(budgets.get(key)) < 1:
                        raise ValueError
                except (TypeError, ValueError):
                    errors.append(f"pipeline.yaml budgets.{key} must be a positive integer")
    except Exception as exc:
        errors.append(f"pipeline.yaml validation failed: {exc}")

snippet = config_dir / "hermes-config.snippet.yaml"
if snippet.exists() and yaml is not None:
    try:
        frag = yaml.safe_load(snippet.read_text(encoding="utf-8")) or {}
        if frag.get("timezone") != "Australia/Sydney":
            errors.append("config snippet timezone mismatch")
        if (frag.get("approvals") or {}).get("cron_mode") != "deny":
            errors.append("config snippet approvals.cron_mode must be deny")
        cron_frag = frag.get("cron") or {}
        if cron_frag.get("max_parallel_jobs") != 2:
            errors.append("config snippet cron.max_parallel_jobs must be 2")
        if cron_frag.get("wrap_response") is not False:
            errors.append("config snippet cron.wrap_response must be false")
        if cron_frag.get("mirror_delivery") is not True:
            errors.append("config snippet cron.mirror_delivery must be true")
        pt = frag.get("platform_toolsets") or {}
        if pt.get("cron") != []:
            errors.append("config snippet platform_toolsets.cron must be []")
        for platform in ("telegram", "discord"):
            entries = pt.get(platform)
            if not isinstance(entries, list):
                errors.append(f"config snippet platform_toolsets.{platform} missing")
                continue
            if "skills" not in entries:
                errors.append(f"config snippet platform_toolsets.{platform} must include skills")
            if not ({"mcp-jobsearch_ops", "jobsearch_ops"} & set(map(str, entries))):
                errors.append(
                    f"config snippet platform_toolsets.{platform} must include mcp-jobsearch_ops"
                )
        auto_load = (frag.get("skills") or {}).get("auto_load")
        if not isinstance(auto_load, list) or "jobsearch-ops" not in auto_load:
            errors.append("config snippet skills.auto_load must include jobsearch-ops")
        servers = frag.get("mcp_servers") or {}
        expected_servers = {
            "jobsearch_eval", "jobsearch_tailor", "jobsearch_review",
            "jobsearch_ops", "jobsearch_submit",
        }
        if set(servers) != expected_servers:
            errors.append(f"config snippet mcp_servers mismatch: {sorted(servers)}")
    except Exception as exc:
        errors.append(f"config snippet validation failed: {exc}")

jobs = []
try:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    jobs = manifest.get("jobs", []) if isinstance(manifest, dict) else manifest
    expected_job_count = 15
    if not isinstance(jobs, list) or len(jobs) != expected_job_count:
        errors.append(
            f"cron manifest must contain {expected_job_count} jobs, got "
            f"{len(jobs) if isinstance(jobs, list) else type(jobs).__name__}"
        )
        jobs = jobs if isinstance(jobs, list) else []
    else:
        names = {job.get("name") for job in jobs if isinstance(job, dict)}
        if len(names) != expected_job_count or None in names:
            errors.append("cron manifest job names missing or duplicated")
        for job in jobs:
            if not isinstance(job, dict) or not job.get("name") or not job.get("schedule"):
                errors.append(f"invalid manifest job entry: {job}")
                continue
            if not job.get("no_agent"):
                for key in ("model", "provider", "reasoning_effort"):
                    if not job.get(key):
                        errors.append(
                            f"LLM manifest job {job.get('name')} missing {key} pin"
                        )
                enabled_toolsets = job.get("enabled_toolsets")
                if (
                    not isinstance(enabled_toolsets, list)
                    or not enabled_toolsets
                    or not all(
                        isinstance(item, str) and item.strip()
                        for item in enabled_toolsets
                    )
                ):
                    errors.append(
                        f"LLM manifest job {job.get('name')} must declare non-empty enabled_toolsets"
                    )
except Exception as exc:
    errors.append(f"cron manifest invalid JSON: {exc}")

if yaml is not None and skills_dir.is_dir():
    for skill_md in sorted(skills_dir.glob("*/SKILL.md")):
        try:
            text = skill_md.read_text(encoding="utf-8")
            if not text.startswith("---\n"):
                errors.append(f"skill missing frontmatter: {skill_md}")
                continue
            fm = yaml.safe_load(text.split("---", 2)[1]) or {}
            for key in ("name", "description", "version"):
                if not fm.get(key):
                    errors.append(f"skill {skill_md.parent.name} missing frontmatter key {key}")
            meta = ((fm.get("metadata") or {}).get("hermes") or {})
            for key in ("tags", "category", "requires_toolsets"):
                if key not in meta:
                    errors.append(f"skill {skill_md.parent.name} missing metadata.hermes.{key}")
            req = meta.get("requires_toolsets") or []
            if not isinstance(req, list) or not req:
                errors.append(f"skill {skill_md.parent.name} requires_toolsets must be a non-empty list")
            else:
                for ts in req:
                    if not str(ts).startswith("mcp-"):
                        errors.append(
                            f"skill {skill_md.parent.name} requires_toolsets must use mcp-<server> names: {ts}"
                        )
        except Exception as exc:
            errors.append(f"skill validation failed {skill_md}: {exc}")

for job in jobs:
    script = job.get("script") if isinstance(job, dict) else None
    if script and not (scripts_dir / script).is_file():
        errors.append(f"missing cron script: {scripts_dir / script}")

if errors:
    print("Config validation: FAILED")
    for err in errors:
        print(f"  - {err}")
    sys.exit(1)

skill_count = len(list(skills_dir.glob("*/SKILL.md"))) if skills_dir.is_dir() else 0
script_count = len(list(scripts_dir.glob("js_*.sh"))) if scripts_dir.is_dir() else 0
print(f"Config validation: OK ({skill_count} skills, {script_count} scripts, {len(jobs)} cron jobs)")
PY

# --- Summarize managed cron jobs (--apply-cron is the required path) ---
echo
echo "=== Hermes cron jobs managed from $JS_HOME/cron_manifest.json ==="
"$VALIDATOR_PY" - "$JS_HOME/cron_manifest.json" <<'PY'
import json
import sys

manifest = json.loads(open(sys.argv[1], encoding="utf-8").read())
jobs = manifest.get("jobs", manifest) if isinstance(manifest, dict) else manifest
for job in jobs:
    kind = "no_agent" if job.get("no_agent") else "LLM"
    toolsets = ",".join(str(x) for x in (job.get("enabled_toolsets") or [])) or "-"
    model = f"{job.get('model')}@{job.get('provider')}" if job.get("model") else "-"
    print(f"- {job['name']}: {job['schedule']} [{kind}; toolsets={toolsets}; model={model}]")
PY
echo "=== end cron manifest summary ==="
echo
echo "IMPORTANT: run install.sh --apply-cron (required) to create missing jobs and"
echo "           reconcile existing entries in $HERMES_HOME/cron/jobs.json, including"
echo "           parsed schedule dicts, prompt, skills, deliver, script, catch_up,"
echo "           enabled_toolsets, and model/provider/reasoning_effort pins."
echo "           Do not copy/paste manual cron creation commands: the CLI cannot pin"
echo "           per-job enabled_toolsets and would leave cron jobs unsafe."

# --- Idempotent cron application + reconciliation ---
if [ "$APPLY_CRON" -eq 1 ]; then
  if [ "$DRY_RUN" -eq 1 ]; then
    log "DRY-RUN: would create missing cron jobs and reconcile existing jobs in $HERMES_HOME/cron/jobs.json"
  else
    HERMES_BIN="${HERMES_BIN:-}"
    if [ -z "$HERMES_BIN" ]; then
      if command -v hermes >/dev/null 2>&1; then
        HERMES_BIN="$(command -v hermes)"
      elif [ -x "/opt/hermes/bin/hermes" ]; then
        HERMES_BIN="/opt/hermes/bin/hermes"
      elif [ -x "$HERMES_HOME/bin/hermes" ]; then
        HERMES_BIN="$HERMES_HOME/bin/hermes"
      fi
    fi
    if [ -z "$HERMES_BIN" ] || [ ! -x "$HERMES_BIN" ]; then
      HERMES_BIN=""
    fi
    HERMES_HOME="$HERMES_HOME" "$VALIDATOR_PY" - "$JS_HOME/cron_manifest.json" "$HERMES_HOME" "$HERMES_BIN" <<'PY'
import contextlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

manifest_path = Path(sys.argv[1])
hermes_home = Path(sys.argv[2])
hermes_bin = sys.argv[3] if len(sys.argv) > 3 else ""
manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
jobs = manifest.get("jobs", manifest) if isinstance(manifest, dict) else manifest
manifest_timezone = (
    str(manifest.get("timezone") or "").strip() if isinstance(manifest, dict) else ""
)
jobs_file = hermes_home / "cron" / "jobs.json"
cron_dir = hermes_home / "cron"


def _env_override(job_name: str, field: str) -> str | None:
    """Per-job or global env override for LLM pin fields (model/provider/reasoning)."""
    slug = re.sub(r"[^A-Z0-9]+", "_", str(job_name or "").upper()).strip("_")
    short = slug.removeprefix("JOBSEARCH_")
    aliases = [short]
    if short.startswith("EVAL_T"):
        aliases.append(short.split("_", 1)[1])
    elif short == "WEEKLY_REVIEW":
        aliases.extend(["WEEKLY"])
    if short == "TAILOR":
        aliases.append("TAILOR")
    candidates = [
        f"JOBSEARCH_CRON_{slug}_{field}",
        f"JOBSEARCH_CRON_{short}_{field}",
    ]
    for alias in aliases:
        candidates.extend(
            [
                f"JOBSEARCH_CRON_{alias}_{field}",
                f"JOBSEARCH_CRON_{field}_{alias}",
                f"JOBSEARCH_{alias}_{field}",
            ]
        )
    candidates.append(f"JOBSEARCH_CRON_{field}")
    for key in candidates:
        value = os.environ.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return None


# Resolve LLM model/provider/reasoning pins from manifest + env overrides once,
# so both `hermes cron create` and jobs.json reconciliation see the same spec.
effective_jobs: list[dict] = []
for raw_job in jobs:
    if not isinstance(raw_job, dict):
        continue
    job = dict(raw_job)
    for key in ("model", "provider", "reasoning_effort", "base_url"):
        if key in job:
            override = _env_override(str(job.get("name") or ""), key.upper())
            if override:
                job[key] = override
    effective_jobs.append(job)
jobs = effective_jobs

_INTERVAL_RE = re.compile(
    r"^(?:every\s+)?(\d+)\s*(m|min|mins|minute|minutes|h|hr|hrs|hour|hours)$",
    re.IGNORECASE,
)


def parse_schedule_spec(value) -> dict:
    """Mirror Hermes v1.1.2 parse_schedule dict schema (never store a raw string)."""
    if isinstance(value, dict):
        if value.get("kind") not in {"interval", "cron", "once"}:
            raise ValueError(f"invalid schedule dict: {value!r}")
        return dict(value)
    text = str(value or "").strip()
    match = _INTERVAL_RE.match(text)
    if match:
        quantity = int(match.group(1))
        unit = match.group(2).lower()
        minutes = quantity * 60 if unit.startswith("h") else quantity
        if minutes <= 0:
            raise ValueError(f"non-positive interval schedule: {text!r}")
        return {"kind": "interval", "minutes": minutes, "display": f"every {minutes}m"}
    if len(text.split()) >= 5:
        return {"kind": "cron", "expr": text, "display": text}
    raise ValueError(f"unsupported schedule: {text!r}")


def _parse_cron_field(field: str, lo: int, hi: int) -> set[int]:
    values: set[int] = set()
    for part in field.split(","):
        part = part.strip()
        if not part:
            raise ValueError(f"empty cron field part in {field!r}")
        step = 1
        if "/" in part:
            part, step_text = part.split("/", 1)
            step = int(step_text)
        if part == "*":
            start, end = lo, hi
        elif "-" in part:
            start_text, end_text = part.split("-", 1)
            start, end = int(start_text), int(end_text)
        else:
            start = end = int(part)
        if start < lo or end > hi or step <= 0:
            raise ValueError(f"cron field out of range: {field!r}")
        values.update(range(start, end + 1, step))
    return values


def compute_next_run(schedule: dict, tz_name: str | None) -> str | None:
    try:
        tz = ZoneInfo(tz_name) if tz_name else timezone.utc
    except Exception:
        tz = timezone.utc
    now = datetime.now(timezone.utc).astimezone(tz)
    kind = schedule.get("kind")
    if kind == "interval":
        try:
            minutes = int(schedule.get("minutes"))
        except (TypeError, ValueError):
            return None
        if minutes <= 0:
            return None
        next_dt = (now.astimezone(timezone.utc) + timedelta(minutes=minutes)).astimezone(tz)
        return next_dt.replace(microsecond=0).isoformat()
    if kind == "cron":
        parts = str(schedule.get("expr") or "").split()
        if len(parts) == 6:
            # 6-field cron with seconds: ignore seconds for next minute match.
            parts = parts[1:]
        if len(parts) != 5:
            return None
        try:
            minutes_set = _parse_cron_field(parts[0], 0, 59)
            hours_set = _parse_cron_field(parts[1], 0, 23)
            days_set = _parse_cron_field(parts[2], 1, 31)
            months_set = _parse_cron_field(parts[3], 1, 12)
            dows_set = _parse_cron_field(parts[4], 0, 7)
        except Exception:
            return None
        if 7 in dows_set:
            dows_set.add(0)
        dom_all = parts[2].strip() == "*"
        dow_all = parts[4].strip() == "*"
        candidate = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
        limit = candidate + timedelta(days=366)
        while candidate <= limit:
            if candidate.month not in months_set:
                candidate = (candidate + timedelta(days=1)).replace(
                    hour=0, minute=0, second=0, microsecond=0
                )
                continue
            dom_ok = candidate.day in days_set
            cron_dow = (candidate.weekday() + 1) % 7
            dow_ok = cron_dow in dows_set
            if dom_all and dow_all:
                date_ok = True
            elif dom_all:
                date_ok = dow_ok
            elif dow_all:
                date_ok = dom_ok
            else:
                date_ok = dom_ok or dow_ok
            if not date_ok:
                candidate = (candidate + timedelta(days=1)).replace(
                    hour=0, minute=0, second=0, microsecond=0
                )
                continue
            if candidate.hour not in hours_set:
                candidate = (candidate + timedelta(hours=1)).replace(
                    minute=0, second=0, microsecond=0
                )
                continue
            if candidate.minute not in minutes_set:
                candidate = (candidate + timedelta(minutes=1)).replace(
                    second=0, microsecond=0
                )
                continue
            return candidate.isoformat()
        return None
    if kind == "once":
        return schedule.get("run_at")
    return None


class JobsFileError(RuntimeError):
    """Raised when Hermes's jobs.json cannot be read/parsed safely."""


@contextlib.contextmanager
def jobs_lock():
    """Exclusive flock on Hermes's <cron>/.jobs.lock; fail closed on error."""
    try:
        import fcntl as _fcntl
    except Exception as exc:
        raise RuntimeError(f"cannot import fcntl for Hermes cron lock: {exc}") from exc
    lock_path = cron_dir / ".jobs.lock"
    try:
        cron_dir.mkdir(parents=True, exist_ok=True)
        lock_fp = open(lock_path, "a+")
    except Exception as exc:
        raise RuntimeError(f"cannot open Hermes cron lock {lock_path}: {exc}") from exc
    try:
        deadline = time.monotonic() + 2.0
        while True:
            try:
                _fcntl.flock(lock_fp.fileno(), _fcntl.LOCK_EX | _fcntl.LOCK_NB)
                break
            except BlockingIOError as exc:
                if time.monotonic() >= deadline:
                    raise RuntimeError(
                        f"cannot acquire Hermes cron lock {lock_path}: "
                        "another process is holding it"
                    ) from exc
                time.sleep(0.1)
            except Exception as exc:
                raise RuntimeError(
                    f"cannot acquire Hermes cron lock {lock_path}: {exc}"
                ) from exc
        try:
            yield
        finally:
            try:
                _fcntl.flock(lock_fp.fileno(), _fcntl.LOCK_UN)
            except Exception:
                pass
    finally:
        try:
            lock_fp.close()
        except Exception:
            pass


def read_jobs_file():
    if not jobs_file.exists():
        return None
    try:
        raw = jobs_file.read_text(encoding="utf-8-sig")
    except Exception as exc:
        raise JobsFileError(f"cannot read existing {jobs_file}: {exc}") from exc
    if not raw.strip():
        raise JobsFileError(f"existing {jobs_file} is empty/corrupt JSON")
    try:
        data = json.loads(raw)
    except Exception as exc:
        raise JobsFileError(f"existing {jobs_file} is corrupt JSON: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
        raise JobsFileError(
            f"existing {jobs_file} has invalid structure: expected object with a jobs list"
        )
    return data


def validate_job_spec(job) -> None:
    if not isinstance(job, dict) or not job.get("name") or not job.get("schedule"):
        raise RuntimeError(f"invalid manifest job entry: {job}")
    if not job.get("no_agent"):
        toolsets = job.get("enabled_toolsets")
        if (
            not isinstance(toolsets, list)
            or not toolsets
            or not all(isinstance(item, str) and item.strip() for item in toolsets)
        ):
            raise RuntimeError(
                f"LLM manifest job {job.get('name')} must declare non-empty enabled_toolsets"
            )


def reconcile_jobs(data, specs_by_name) -> list[str]:
    changed: list[str] = []
    for stored in data["jobs"]:
        if not isinstance(stored, dict):
            continue
        spec = specs_by_name.get(stored.get("name"))
        if not spec:
            continue
        before = json.dumps(stored, sort_keys=True)
        parsed_schedule = parse_schedule_spec(spec.get("schedule"))
        schedule_changed = stored.get("schedule") != parsed_schedule
        stored["schedule"] = parsed_schedule
        stored["schedule_display"] = parsed_schedule.get(
            "display", str(spec.get("schedule") or "")
        )
        job_tz = spec.get("timezone") or manifest_timezone
        if job_tz:
            stored["timezone"] = str(job_tz)
        paused = stored.get("state") == "paused" or stored.get("enabled") is False
        existing_next = stored.get("next_run_at")
        if schedule_changed or not valid_iso(existing_next):
            if not paused:
                next_run = compute_next_run(parsed_schedule, job_tz)
                if next_run:
                    stored["next_run_at"] = next_run
        if "prompt" in spec:
            stored["prompt"] = spec.get("prompt")
        else:
            stored.pop("prompt", None)
        skills = list(spec.get("skills") or [])
        stored["skills"] = skills
        stored["skill"] = skills[0] if skills else None
        if "deliver" in spec:
            stored["deliver"] = spec.get("deliver")
        if "script" in spec:
            stored["script"] = spec.get("script")
        else:
            stored.pop("script", None)
        if "catch_up" in spec:
            stored["catch_up"] = bool(spec.get("catch_up"))
        if spec.get("no_agent"):
            # Hermes v1.1.2 interprets [] as a zero-tool allowlist; no_agent
            # jobs must omit the field (or keep None) instead.
            stored.pop("enabled_toolsets", None)
            stored.pop("enabled_toolsets_defaulted", None)
        else:
            toolsets = spec.get("enabled_toolsets")
            if (
                not isinstance(toolsets, list)
                or not toolsets
                or not all(isinstance(item, str) and item.strip() for item in toolsets)
            ):
                raise RuntimeError(
                    f"LLM manifest job {spec.get('name')} must declare non-empty enabled_toolsets"
                )
            stored["enabled_toolsets"] = list(toolsets)
            stored.pop("enabled_toolsets_defaulted", None)
        if "no_agent" in spec:
            stored["no_agent"] = bool(spec.get("no_agent"))
        if "jitter_seconds" in spec:
            stored["jitter_seconds"] = int(spec["jitter_seconds"])
        else:
            stored.pop("jitter_seconds", None)
        for key in ("model", "provider", "base_url", "reasoning_effort"):
            if key in spec:
                stored[key] = spec.get(key) or None
        if json.dumps(stored, sort_keys=True) != before:
            changed.append(str(stored.get("name")))
    return changed


def write_jobs_atomic(data) -> None:
    tmp = jobs_file.with_name(f".{jobs_file.name}.{os.getpid()}.tmp")
    try:
        mode = jobs_file.stat().st_mode & 0o777 if jobs_file.exists() else 0o600
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(data, indent=2))
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, jobs_file)
    except Exception as exc:
        try:
            if tmp.exists():
                tmp.unlink()
        except Exception:
            pass
        raise RuntimeError(f"cannot atomically write {jobs_file}: {exc}") from exc


def valid_iso(value) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        return True
    except ValueError:
        return False


env = dict(os.environ)
env["HERMES_HOME"] = str(hermes_home)


def create_job_args(job) -> list[str]:
    args = [hermes_bin, "cron", "create", str(job["schedule"])]
    if not job.get("no_agent") and job.get("prompt"):
        args.append(str(job["prompt"]))
    args += ["--name", str(job["name"])]
    if job.get("no_agent"):
        args.append("--no-agent")
    if job.get("script"):
        args += ["--script", str(job["script"])]
    for skill in job.get("skills") or []:
        args += ["--skill", str(skill)]
    if job.get("deliver"):
        args += ["--deliver", str(job["deliver"])]
    if job.get("jitter_seconds") is not None:
        args += ["--jitter-seconds", str(int(job["jitter_seconds"]))]
    if job.get("catch_up") is True:
        args += ["--catch-up", "on"]
    elif job.get("catch_up") is False:
        args += ["--catch-up", "off"]
    if job.get("model"):
        args += ["--model", str(job["model"])]
    if job.get("provider"):
        args += ["--provider", str(job["provider"])]
    if job.get("reasoning_effort"):
        args += ["--reasoning-effort", str(job["reasoning_effort"])]
    job_tz = job.get("timezone") or manifest_timezone
    if job_tz:
        args += ["--timezone", str(job_tz)]
    return args


try:
    with jobs_lock():
        for job in jobs:
            validate_job_spec(job)
        specs_by_name = {
            str(j.get("name")): j for j in jobs if isinstance(j, dict)
        }
        data = read_jobs_file()
        existing_names = {
            j.get("name") for j in (data["jobs"] if data else []) if isinstance(j, dict)
        }
        missing_jobs = []
        for job in jobs:
            name = str(job.get("name"))
            if name in existing_names:
                print(f"cron job exists, will reconcile: {name}")
            else:
                missing_jobs.append(job)

        missing_without_binary = [
            str(job.get("name")) for job in missing_jobs if not hermes_bin
        ]
        if missing_without_binary:
            raise RuntimeError(
                "--apply-cron could not create missing cron job(s) because no hermes "
                f"binary was found: {', '.join(missing_without_binary)}"
            )
        created_any = False
        try:
            for job in missing_jobs:
                args = create_job_args(job)
                print("RUN:", " ".join(args))
                try:
                    subprocess.run(args, check=True, env=env, timeout=60)
                except Exception as exc:
                    raise RuntimeError(
                        f"hermes cron create failed for {job.get('name')}: {exc}"
                    ) from exc
                created_any = True
        finally:
            # Always reconcile under the same lock so newly created LLM jobs
            # receive their non-empty enabled_toolsets before the lock is released.
            current = read_jobs_file()
            if current is not None:
                changed = reconcile_jobs(current, specs_by_name)
                if changed:
                    write_jobs_atomic(current)
                    print(
                        f"Reconciled cron jobs in {jobs_file}: {', '.join(changed)}"
                    )
                else:
                    print(f"Cron jobs already up to date in {jobs_file}")
except (JobsFileError, RuntimeError, ValueError, OSError) as exc:
    print(f"ERROR: {exc}", file=sys.stderr)
    sys.exit(1)
PY
    log "Cron jobs applied and reconciled (idempotent)"
  fi
fi

# If run as root inside the container, keep files owned by the data volume owner.
if [ "$DRY_RUN" -eq 0 ] && [ "$(id -u)" -eq 0 ] && [ -d "$HERMES_HOME" ]; then
  DATA_OWNER="$(stat -c '%u:%g' "$HERMES_HOME" 2>/dev/null || true)"
  if [ -n "$DATA_OWNER" ] && [ "$DATA_OWNER" != "0:0" ]; then
    chown -R "$DATA_OWNER" "$JS_HOME" "$VENV_DIR" "$HERMES_HOME/skills" "$HERMES_HOME/scripts" 2>/dev/null || true
  fi
fi

log "Done."
