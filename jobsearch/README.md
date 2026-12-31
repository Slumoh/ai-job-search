# Hermes Autonomous Job Search Engine (`jobsearch`)

A self-contained, zero-token-first, prompt-injection-isolated job discovery, evaluation, CV tailoring, and staged-autonomy submission engine built natively for **NousResearch Hermes Agent Docker** (`/opt/data`) and local CLI workflows.

## Architecture Highlights
- **Zero-Token 4-Lane Discovery:** Direct public ATS APIs (Greenhouse, Ashby, Lever, Workday, Teamtailor, Recruitee XML, BambooHR, Breezy, Workable), `freehire`, remote public APIs/RSS (Himalayas, WeWorkRemotely, RemoteOK, Arbeitnow, Working Nomads, NoDesk), IMAP email-alert ingestion, and optional low-volume JobSpy.
- **SQLite WAL State Machine:** Transactional `BEGIN IMMEDIATE` leases, cross-portal deduplication, 90-day repost/ghost tracking (never resetting `first_seen_at`), and at-most-once idempotency keys.
- **Tiered Evaluation & Separate Risk Scores:** Deterministic Tier 0 scam/task-fraud/unpaid/senior/integrity gate → isolated MCP Tier 1/Tier 2 LLM subscores → deterministic Python `worth_it_score`, `scam_risk`, `ghost_risk`, and `freshness_score`.
- **Evidence-Locked CV Tailoring & Mechanical QA:** Master `profile.yaml` evidence ledger → HTML+CSS → Chromium PDF + `.docx` companion → `pdftotext`/`pdfinfo`/cliché/fact verification gate.
- **Staged Autonomy Submission:** Tier 1 direct email (caps + cooldowns + dry-run), Tier 2 Greenhouse/Lever/Ashby deterministic Playwright/CDP prefill + readback + human handoff on CAPTCHA/OTP/submit, Tier 3 Workday/SEEK/LinkedIn instant apply-pack + 90-word outreach draft.
- **Hermes Docker Bundle:** See `../hermes/DEPLOY.md` for one-command installation into `/opt/data`.

## Quick Start (Local)
```bash
cd jobsearch
uv venv && uv pip install -e ".[dev,pdf]"
cp config/profile.example.yaml config/profile.yaml
# Edit config/profile.yaml with your real details
.venv/bin/jobsearch doctor
.venv/bin/jobsearch scan --tier fast
```
