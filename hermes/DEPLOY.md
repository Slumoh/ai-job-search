# Hermes Agent + JobSearch Deployment Runbook

This bundle runs `jobsearch` inside the official **NousResearch Hermes Agent**
Docker image (`v1.1.2`, s6-overlay supervised) with all persistent state under
`/opt/data`:

- Hermes config/secrets/skills/scripts/cron: `/opt/data/...`
- JobSearch runtime home + SQLite DB + reports: `/opt/data/jobsearch`
- Isolated JobSearch Python venv: `/opt/data/venvs/jobsearch`
- Split MCP servers: `jobsearch_eval`, `jobsearch_tailor`, `jobsearch_review`,
  `jobsearch_ops`, `jobsearch_submit` (each spawned via
  `/opt/data/venvs/jobsearch/bin/python -m jobsearch.mcp --surface <name>`)

The default posture is **`approval_required` + `dry_run: true`**. Nothing is
submitted until you explicitly approve a job and later flip the config switch.

---

## 0. Prerequisites

- Docker Engine + Docker Compose v2 (`docker compose version`)
- A model API key for Hermes (Nous Portal, OpenRouter, Anthropic, etc.)
  - Cron LLM jobs are pinned to OpenRouter DeepSeek models (`deepseek/deepseek-v4.1-flash`
    for T1/weekly review, `deepseek/deepseek-v4-pro` for T2/tailor), so set
    `OPENROUTER_API_KEY` if you keep those defaults. Pinned jobs do **not**
    fall back to `fallback_providers`; if the pinned provider key is missing
    the cron preflight blocks the run.
- Optional messaging credentials (Telegram bot token, Discord bot token)
- Optional JobSearch SMTP/IMAP credentials for email alerts, outcome/OA
  watches, and Tier 1 email applications (never commit secrets to git)

Run from the `hermes/` directory unless noted otherwise.

---

## 1. Build and start the gateway container

```bash
cd /path/to/ai-job-search/hermes
HERMES_UID=$(id -u) HERMES_GID=$(id -g) docker compose up -d --build gateway
docker compose logs -f gateway   # wait for s6/gateway startup, then Ctrl-C
```

`HERMES_UID`/`HERMES_GID` map the container's `hermes` user to the owner of
`/opt/data`. The named volume `hermes-data` is the default persistent store;
to use a host directory instead, swap the volume line in `docker-compose.yml`
for the commented bind mount (do not use both).

---

## 2. Install the JobSearch bundle (skills, scripts, isolated venv, config validation)

Run inside the container as the `hermes` user so newly written files stay
owned correctly:

```bash
docker compose exec -u hermes gateway \
  bash /opt/hermes-deploy/install.sh --hermes-home /opt/data
```

The installer is idempotent and:

- builds `/opt/data/venvs/jobsearch` from `/opt/jobsearch-src`, installing
  `jobsearch[browser,pdf]` (Playwright + pypdf) with a clean fallback to base
  `jobsearch` if extras are unavailable offline — if the fallback triggers, live
  Tier 2 prefill and PDF QA are degraded
- copies `pipeline.yaml`, `sources.yaml`, `rubric.yaml`, `profile.example.yaml`
  into `/opt/data/jobsearch/config` **without overwriting** an existing
  `profile.yaml`, config, or SQLite DB
- copies the 4 Hermes skills into `/opt/data/skills/`
- copies the 15 `js_*.sh` scripts into `/opt/data/scripts/` (mode 0755)
- validates configs, `cron_manifest.json`, skills, and scripts
- summarizes the 15 managed cron jobs from `cron_manifest.json` (use
  `--apply-cron`, never manual copy/paste commands)

Verify (the `chromium` check follows the Hermes pointer file
`/etc/hermes/chromium-executable-path`):

```bash
docker compose exec -u hermes gateway \
  /opt/data/venvs/jobsearch/bin/jobsearch doctor --json
```

---

## 3. Configure Hermes credentials and messaging (`.env`)

Hermes keeps provider keys and messaging tokens in **`/opt/data/.env`** (not in
`config.yaml`, never in git). Create/edit it inside the container or via the
volume, for example:

```bash
docker compose exec -u hermes gateway \
  /opt/hermes/bin/hermes setup        # interactive provider/model setup
```

Or edit `/opt/data/.env` directly with the needed keys (chmod 600):

```dotenv
# Model provider (pick what you use; OPENROUTER_API_KEY is required for the
# default pinned cron models unless you override them)
OPENROUTER_API_KEY=...
# or NOUS_API_KEY=...
# or ANTHROPIC_API_KEY=...

# Telegram (required for submit/outbox/weekly/watchdog deliveries and for
# two-way approval replies like "approve 42", "status", "pause", "resume")
TELEGRAM_BOT_TOKEN=123456:replace-me
TELEGRAM_ALLOWED_USERS=123456789
# REQUIRED so cron --deliver telegram has a target. A Telegram DM chat id is
# your numeric user id; alternatively send /sethome in the bot chat.
# Without this, no_agent outbox scripts still mark rows sent, so alerts are lost.
TELEGRAM_HOME_CHANNEL=123456789

# Discord (optional alternative/extra gateway)
# DISCORD_BOT_TOKEN=...
# DISCORD_ALLOWED_USERS=...
# DISCORD_HOME_CHANNEL=123456789012345678
# Discord defaults to DISCORD_REQUIRE_MENTION=true: in a server channel bare
# "approve 42" won't reach the bot unless you DM it, @mention it, or add the
# channel to DISCORD_FREE_RESPONSE_CHANNELS.

# JobSearch email secrets (optional; consumed by /opt/data/jobsearch/.env)
# These live in /opt/data/jobsearch/.env, not in config.yaml:
# JOBSEARCH_SMTP_HOST=smtp.example.com
# JOBSEARCH_SMTP_PORT=587
# JOBSEARCH_SMTP_USER=...
# JOBSEARCH_SMTP_PASS=...
# JOBSEARCH_FROM_EMAIL=you@example.com
# JOBSEARCH_IMAP_HOST=imap.example.com
# JOBSEARCH_IMAP_PORT=993
# JOBSEARCH_IMAP_USER=...
# JOBSEARCH_IMAP_PASS=...
```

If using IMAP alerts or Tier 1 email, write those `JOBSEARCH_*` variables to
`/opt/data/jobsearch/.env` (`chmod 600`) and set `imap_alerts.enabled: true` in
`/opt/data/jobsearch/config/sources.yaml` when ready. The
`jobsearch-outcomes-watch` cron also loads `/opt/data/jobsearch/.env`.

---

## 4. Merge the Hermes config fragment

`config.snippet.yaml` (also copied by the installer to
`/opt/data/jobsearch/config/hermes-config.snippet.yaml`) contains the required
Hermes settings:

- `timezone: Australia/Sydney`
- `approvals.cron_mode: deny`
- `cron.max_parallel_jobs: 2`, `cron.wrap_response: false`,
  `cron.mirror_delivery: true` (raw outbox deliveries mirrored into the chat
  session so replies have context)
- `platform_toolsets.cron: []` (restrictive baseline so cron jobs never inherit
  broad default toolsets when a job omits `enabled_toolsets`)
- `platform_toolsets.telegram: ["skills", "mcp-jobsearch_ops"]` and
  `platform_toolsets.discord: ["skills", "mcp-jobsearch_ops"]` so Telegram/
  Discord replies only expose the ops command surface (no terminal/browser)
- `skills.auto_load: [jobsearch-ops]` so interactive `approve`/`skip`/`status`/
  `outcome`/`pause`/`resume`/`prep` commands are mapped reliably
- `browser.cloud_provider: local`
- all 5 `mcp_servers` entries with `trust: full` and
  `env: JOBSEARCH_HOME=/opt/data/jobsearch`

If `/opt/data/config.yaml` does not exist yet, copy the snippet as a starting
point after `hermes setup`; if it exists, merge (deep-merge) the keys without
losing your model/messaging settings. From `hermes/`:

```bash
docker compose cp config.snippet.yaml gateway:/opt/data/config.snippet.yaml
docker compose exec -u hermes gateway python3 - <<'PY'
import os, shutil
from pathlib import Path
import yaml

home = Path("/opt/data")
cfg_path = home / "config.yaml"
snippet_path = home / "config.snippet.yaml"
frag = yaml.safe_load(snippet_path.read_text(encoding="utf-8")) or {}

def deep_merge(base, extra):
    out = dict(base or {})
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out

if cfg_path.exists():
    shutil.copy2(cfg_path, home / "config.yaml.bak")
    current = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
else:
    current = {}
merged = deep_merge(current, frag)
cfg_path.write_text(yaml.safe_dump(merged, sort_keys=False), encoding="utf-8")
print("Merged config snippet into", cfg_path)
PY
```

Restart the gateway after changing `config.yaml`:
`docker compose up -d --force-recreate gateway`.

### Optional Webapp / Agent Screen config (read before enabling)

Only add `webapp` if you use the `desktop` profile. A **non-loopback**
`webapp.host` (e.g. `0.0.0.0`) engages Hermes v1.1.2's **sign-in gate**; without
a configured auth provider the gateway refuses to start the Webapp listener and
`http://127.0.0.1:9120` will not load. Configure an auth provider first (see
section 9), then add:

```yaml
webapp:
  enabled: true
  host: 0.0.0.0
  port: 9120
```

---

## 5. Fill in the candidate profile

The pipeline deliberately refuses live submissions while `[YOUR_*]` placeholders
remain. Copy the example and edit **`/opt/data/jobsearch/config/profile.yaml`**
(install/sync will never overwrite it):

```bash
docker compose exec -u hermes gateway bash -lc \
  'test -f /opt/data/jobsearch/config/profile.yaml || cp /opt/data/jobsearch/config/profile.example.yaml /opt/data/jobsearch/config/profile.yaml'
# Edit on host if you use a bind mount, or inside container:
docker compose exec -u hermes gateway vi /opt/data/jobsearch/config/profile.yaml
```

Validate the profile and evidence ledger:

```bash
docker compose exec -u hermes gateway \
  /opt/data/venvs/jobsearch/bin/jobsearch profile validate
```

---

## 6. Install the 15 Hermes cron jobs

**`--apply-cron` is the required path.** Do not copy/paste manual
`hermes cron create` commands: the v1.1.2 CLI cannot pin per-job
`enabled_toolsets`, so manual creation silently omits the narrow toolset
restrictions and leaves jobs exposed to the broad default toolsets. The
installer creates missing jobs (passing `--model`/`--provider`/
`--reasoning-effort`/`--timezone` where configured) and reconciles existing
entries in `/opt/data/cron/jobs.json` idempotently under Hermes's `.jobs.lock`
(updating the parsed `schedule` dict — never a raw string, recomputing
`next_run_at`/`schedule_display` — plus `prompt`, `skills`, `deliver`, `script`,
`catch_up`, `enabled_toolsets`, and `model`/`provider`/`reasoning_effort` pins):

```bash
docker compose exec -u hermes gateway \
  bash /opt/hermes-deploy/install.sh --hermes-home /opt/data --apply-cron
docker compose exec -u hermes gateway hermes cron list
```

Re-run the same command (or `sync.sh --hermes-home /opt/data`) after pulling
updates so changed schedules/prompts/toolsets/pins are reconciled on existing
jobs. `jitter_seconds` only applies to cron expressions in v1.1.2, which is why
`jobsearch-scan-fast` uses `*/20 * * * *` rather than `every 20m`.

Expected jobs:

| Job | Schedule (Sydney) | Mode | Toolsets | Model pin |
|---|---|---|---|---|
| `jobsearch-scan-fast` | `*/20 * * * *` (jitter 60s) | no_agent script | — | — |
| `jobsearch-email-watch` | every 10m | no_agent script | — | — |
| `jobsearch-outcomes-watch` | every 2m | no_agent script | — | — |
| `jobsearch-outreach-remind` | `0 9 * * 1-5` | no_agent script | — | — |
| `jobsearch-scan-slow` | `0 */4 * * *` | no_agent script | — | — |
| `jobsearch-liveness` | `30 */6 * * *` | no_agent script | — | — |
| `jobsearch-eval-t1` | every 25m | LLM (`jobsearch-evaluate`) | `jobsearch_eval` | `deepseek/deepseek-v4.1-flash` (openrouter, low) |
| `jobsearch-eval-t2` | every 30m | LLM (`jobsearch-evaluate`) | `jobsearch_eval` | `deepseek/deepseek-v4-pro` (openrouter, medium) |
| `jobsearch-tailor` | every 30m | LLM (`jobsearch-tailor`) | `jobsearch_tailor` | `deepseek/deepseek-v4-pro` (openrouter, medium) |
| `jobsearch-render-qa` | every 15m | no_agent script | — | — |
| `jobsearch-submit` | every 15m | no_agent script | — | — |
| `jobsearch-outbox` | every 2m | no_agent script | — | — |
| `jobsearch-weekly-review` | `0 9 * * 0` | LLM (`jobsearch-ops`) | `jobsearch_review` | `deepseek/deepseek-v4.1-flash` (openrouter, low) |
| `jobsearch-backup` | `0 3 * * *` | no_agent script | — | — |
| `jobsearch-watchdog` | `0 */6 * * *` | no_agent script | — | — |

The T2 and tailor batch sizes are pinned in
`/opt/data/jobsearch/config/pipeline.yaml` (`budgets.t2_batch_size: 1`,
`budgets.tailor_batch_size: 3`) so gate output wakes with at most 1 deep
evaluation or 3 tailoring jobs per tick.

**Model pin overrides**: the installer accepts env overrides while applying the
manifest:

- Global: `JOBSEARCH_CRON_MODEL`, `JOBSEARCH_CRON_PROVIDER`,
  `JOBSEARCH_CRON_REASONING_EFFORT`
- Per job: `JOBSEARCH_CRON_<SLUG>_<FIELD>` (e.g.
  `JOBSEARCH_CRON_EVAL_T1_MODEL`, `JOBSEARCH_CRON_EVAL_T2_PROVIDER`,
  `JOBSEARCH_CRON_TAILOR_REASONING_EFFORT`) or short aliases such as
  `JOBSEARCH_CRON_T1_MODEL` / `JOBSEARCH_CRON_T2_MODEL` /
  `JOBSEARCH_CRON_TAILOR_MODEL`

Example: `JOBSEARCH_CRON_PROVIDER=deepseek JOBSEARCH_CRON_MODEL=deepseek-chat
bash install.sh --apply-cron`. Pinned jobs do not walk
`fallback_providers`; if the pinned provider key is missing, the run is blocked
by preflight instead of silently falling back.

Verify MCP server health before relying on LLM cron runs:

```bash
docker compose exec -u hermes gateway bash -lc \
  '/opt/data/venvs/jobsearch/bin/python -m jobsearch.mcp --help' # optional smoke
docker compose exec -u hermes gateway hermes mcp test jobsearch_eval
```

---

## 7. Dry-run smoke test (before flipping live)

Everything starts in `approval_required` + `dry_run: true`. Exercise each stage:

```bash
# 1. Health + DB/source checks
docker compose exec -u hermes gateway \
  /opt/data/venvs/jobsearch/bin/jobsearch doctor --json

# 2. One zero-token fast scan (real network fetch, persists to DB)
docker compose exec -u hermes gateway \
  /opt/data/venvs/jobsearch/bin/jobsearch scan --tier fast

# 3. Inspect queue, gate output, and stats (t2 gate wakes <=1 job, tailor <=3)
docker compose exec -u hermes gateway \
  /opt/data/venvs/jobsearch/bin/jobsearch gate --stage t1
docker compose exec -u hermes gateway \
  /opt/data/venvs/jobsearch/bin/jobsearch stats --json

# 4. Generate a weekly report (creates reports/weekly/YYYY-Www.md + .json)
docker compose exec -u hermes gateway \
  /opt/data/venvs/jobsearch/bin/jobsearch weekly-report

# 5. Dry-run submit + outbox + watchdog + new commands
docker compose exec -u hermes gateway \
  /opt/data/venvs/jobsearch/bin/jobsearch submit --limit 2 --dry-run
docker compose exec -u hermes gateway \
  /opt/data/venvs/jobsearch/bin/jobsearch outbox --limit 20
docker compose exec -u hermes gateway \
  /opt/data/venvs/jobsearch/bin/jobsearch watchdog
docker compose exec -u hermes gateway \
  /opt/data/venvs/jobsearch/bin/jobsearch outcomes-watch --help
docker compose exec -u hermes gateway \
  /opt/data/venvs/jobsearch/bin/jobsearch prep-pack --help
docker compose exec -u hermes gateway \
  /opt/data/venvs/jobsearch/bin/jobsearch outreach-remind --help
docker compose exec -u hermes gateway \
  /opt/data/venvs/jobsearch/bin/jobsearch dashboard
docker compose exec -u hermes gateway \
  /opt/data/venvs/jobsearch/bin/jobsearch inbox --json

# 6. Fire a real cron job once and check logs/status
docker compose exec -u hermes gateway hermes cron list
docker compose exec -u hermes gateway hermes cron run <jobsearch-scan-fast-id>
docker compose logs --tail=100 gateway
```

Also verify Telegram delivers an outbox test message by approving a draft (or
inserting a harmless outbox row) only after you are satisfied, and verify a
reply such as `status` or `approve <job_id>` works from the authorized
Telegram/Discord account. Confirm `reports/weekly/` contains the markdown report
with a **Data Limitations** section and that low-sample weeks show raw counts
only.

---

## 8. Flip from dry-run to live (staged autonomy)

1. Approve a job explicitly (via CLI or by replying `approve <job_id>` in
   Telegram/Discord, which calls `ops_approve`):
   ```bash
   docker compose exec -u hermes gateway \
     /opt/data/venvs/jobsearch/bin/jobsearch approve <job_id>
   ```
2. Edit `/opt/data/jobsearch/config/pipeline.yaml`:
   ```yaml
   autonomy:
     mode: approval_required     # keep this until you trust the pipeline
     enable_auto_apply_safe_tier: false
     dry_run: false              # <-- flip from true to false
   ```
3. The `jobsearch-submit` cron script reads `autonomy.dry_run` on every tick
   and passes `--live` only when it is `false` (fail-closed to `--dry-run` if
   config cannot be parsed). Caps (`daily_submission_cap`), company cooldowns,
   and idempotency remain enforced by the Python worker.
4. Only much later, if you want unattended safe-tier email submissions, set
   `mode: auto_apply_safe_tier`, `enable_auto_apply_safe_tier: true`, and keep
   the `safe_tier_allowlist` limited to `direct_email`. Never raise caps or
   disable the approval gate on Tier 2/3.
5. Pause everything immediately at any time (also available as reply `pause` /
   `resume` via the ops MCP surface):
   ```bash
   docker compose exec -u hermes gateway \
     /opt/data/venvs/jobsearch/bin/jobsearch pause --reason "manual stop"
   # resume with: .../jobsearch resume
   ```

---

## 9. Optional: desktop profile / Agent Screen (human handoff, not automatic prefill)

The default `gateway` image is the slim `v1.1.2` image (with poppler-utils).
The optional `desktop` profile builds `Dockerfile.desktop`:
`FROM nousresearch/hermes-agent:v1.1.2-desktop` plus poppler-utils and the
jobsearch source/deploy kit (the stock `-desktop` image does not include
poppler-utils). It shares the same `/opt/data` volume and is mutually exclusive
with the slim gateway because both run a gateway on that volume:

```bash
docker compose stop gateway
HERMES_UID=$(id -u) HERMES_GID=$(id -g) docker compose --profile desktop up -d --build desktop
docker compose logs -f desktop
```

**Sign-in gate before exposing the Webapp:** compose publishes port 9120 on
`127.0.0.1`, but Hermes treats `webapp.host: 0.0.0.0` (needed for the Docker
port mapping) as a non-loopback bind and engages the sign-in gate. With no
auth provider, the gateway refuses to start the Webapp listener and Agent
Screen is unreachable. Configure basic auth (or Nous Portal OAuth) BEFORE
setting `webapp.host: 0.0.0.0`:

```bash
# Basic auth (writes only a password hash; reads password from stdin)
docker compose exec -u hermes desktop \
  hermes webapp password --username admin --password-stdin < /path/to/secret-file
# Then add webapp: {enabled: true, host: 0.0.0.0, port: 9120} to
# /opt/data/config.yaml and restart the desktop container.

# Or Nous Portal OAuth:
# docker compose exec -u hermes desktop hermes auth add nous
# docker compose exec -u hermes desktop hermes webapp register --lan
```

Agent Screen is only safe over a secure context (HTTPS via a reverse proxy, or
the loopback URL opened through an SSH tunnel). Do **not** expect a raw VNC TCP
port: Xvnc in v1.1.2 listens on a `0600` Unix socket only, and the Webapp embeds
noVNC and bridges RFB over authenticated WebSocket `/api/display/ws`. The screen
is **off by default**; start it explicitly in the desktop container with
`hermes computer-use screen start` (or click **Start screen** in the Webapp
pane). `bot_desktop.auto_start` only triggers on a Hermes `computer_use` call or
a headed browser use — the `no_agent` `jobsearch-submit` script does not trigger
it.

**What Tier 2 actually does:** `jobsearch-submit` is a `no_agent` script running
its own **headless** Playwright browser. It fills the form, captures a
pre-submit screenshot, and **closes the browser** — there is no live prefilled
form left on the Agent Screen. Tier 2 outcomes are `needs_user` with the apply
URL, screenshot, and reason in the outbox/Telegram message. To finish manually:

1. Open the apply URL from the notification in your browser (or in the Agent
   Screen's Browser pane after starting the screen).
2. Complete the remaining human steps (login, CAPTCHA/OTP, review, submit).
3. Record the result:
   - via the submit MCP tool `submit_mark_manual_done(job_id=...)` (available to
     Hermes tool surfaces), or
   - via CLI:
     ```bash
     docker compose exec -u hermes desktop \
       /opt/data/venvs/jobsearch/bin/jobsearch outcome <job_id> submitted
     ```
     or reply `outcome <job_id> interview` / `resolved <job_id>` in
     Telegram/Discord.

The `jobsearch_submit` MCP surface only exposes `submit_inspect` and
`submit_mark_manual_done`; there are no Playwright/CDP prefill MCP tools. A
Hermes interactive browser/computer-use session on Agent Screen can help drive
a human takeover, but that is separate from the deterministic `no_agent`
submit script.

To return to the slim gateway: `docker compose stop desktop && docker compose up -d gateway`.

---

## 10. Maintenance, backups, and upgrades

- **Backups**: the `jobsearch-backup` cron runs daily at 03:00 Sydney into
  `/opt/data/jobsearch/backups/jobsearch-<UTC timestamp>.db`. Also back up the
  Hermes data directory (`/opt/data` volume or bind mount) and `.env` files
  securely.
- **Weekly review**: `jobsearch-weekly-review` writes
  `/opt/data/jobsearch/reports/weekly/YYYY-Www.md` + `.json` and delivers a
  digest to Telegram. Tuning proposals are advisory only; the weekly cron uses
  only read/propose review tools (never approves/skips/changes config) and
  respects the `n >= 20` small-sample guard.
- **Outcome/OA watch**: `jobsearch-outcomes-watch` runs every 2 minutes as a
  `no_agent` script (`jobsearch outcomes-watch --limit 50 --quiet`), classifies
  inbound application/OA/interview email and emits P0 reminders; the outbox
  cron also runs every 2 minutes so urgent 48h OA/interview notices reach
  Telegram quickly. Use `jobsearch prep-pack <job_id> --stage oa|interview
  --vendor <vendor>` to generate a prep pack on demand.
- **Outreach follow-ups**: `jobsearch-outreach-remind` runs weekdays at 09:00
  Sydney as a `no_agent` script (`jobsearch outreach-remind --quiet`) and
  enqueues due 5-business-day Same-thread follow-up reminders. Operators can
  inspect pipeline/queue/approval/source health with `jobsearch dashboard`
  (alias: `jobsearch inbox`, add `--json` for machine output).
- **Update code**: pull the repo, then run the idempotent sync (rebuilds the
  isolated venv with `[browser,pdf]` — falling back to base if offline — and
  refreshes scripts/skills/cron jobs; never overwrites `profile.yaml` or the
  SQLite DB):
  ```bash
  docker compose exec -u hermes gateway \
    bash /opt/hermes-deploy/sync.sh --hermes-home /opt/data
  ```
  or rebuild the image and re-run `install.sh --hermes-home /opt/data`.
- **Never** commit `/opt/data`, `.env`, `profile.yaml`, or database backups to
  git.
