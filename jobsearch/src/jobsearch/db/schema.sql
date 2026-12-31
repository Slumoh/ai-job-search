-- SQLite WAL state machine schema for Hermes-native jobsearch engine.
-- Keep separate from Hermes internal state.db.

PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;
PRAGMA wal_autocheckpoint = 1000;

CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS kv_state (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS job_sources (
    source_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    tier TEXT NOT NULL DEFAULT 'fast',
    enabled INTEGER NOT NULL DEFAULT 1,
    config_json TEXT NOT NULL DEFAULT '{}',
    rate_limit_json TEXT NOT NULL DEFAULT '{}',
    cursor_json TEXT NOT NULL DEFAULT '{}',
    etag TEXT,
    last_modified TEXT,
    circuit_state TEXT NOT NULL DEFAULT 'closed',
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    open_until TEXT,
    last_success_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    canonical_key TEXT NOT NULL UNIQUE,
    merged_into_id INTEGER REFERENCES jobs(id),
    canonical_url TEXT NOT NULL,
    apply_url TEXT,
    company TEXT NOT NULL,
    company_norm TEXT NOT NULL,
    title TEXT NOT NULL,
    title_norm TEXT NOT NULL,
    location TEXT NOT NULL DEFAULT '',
    remote_mode TEXT NOT NULL DEFAULT 'unknown',
    employment_type TEXT,
    seniority TEXT,
    salary_min REAL,
    salary_max REAL,
    salary_currency TEXT,
    salary_period TEXT,
    posted_at TEXT,
    deadline_at TEXT,
    description_md TEXT NOT NULL DEFAULT '',
    description_hash TEXT NOT NULL DEFAULT '',
    language TEXT NOT NULL DEFAULT 'en',
    ats_vendor TEXT,
    ats_slug TEXT,
    ats_job_id TEXT,
    is_direct_employer INTEGER NOT NULL DEFAULT 1,
    applicant_count INTEGER,
    primary_source_id TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    repost_count INTEGER NOT NULL DEFAULT 0,
    pipeline_state TEXT NOT NULL DEFAULT 'new',
    role_lane TEXT NOT NULL DEFAULT 'unclassified',
    submission_tier TEXT NOT NULL DEFAULT 'tier3_human_pack',
    priority_band TEXT NOT NULL DEFAULT 'P2',
    t0_flags_json TEXT NOT NULL DEFAULT '{}',
    scam_risk INTEGER NOT NULL DEFAULT 0,
    ghost_risk INTEGER NOT NULL DEFAULT 0,
    freshness_score INTEGER NOT NULL DEFAULT 50,
    fit_score REAL,
    fit_verdict TEXT,
    legitimacy_tier TEXT NOT NULL DEFAULT 'likely_legit',
    worth_it_score REAL,
    confidence REAL,
    integrity_flagged INTEGER NOT NULL DEFAULT 0,
    autonomy_mode TEXT NOT NULL DEFAULT 'approval_required',
    research_json TEXT,
    research_fetched_at TEXT,
    lease_owner TEXT,
    lease_expires_at TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_action_at TEXT,
    failure_class TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_jobs_state_next ON jobs(pipeline_state, next_action_at);
CREATE INDEX IF NOT EXISTS idx_jobs_company_title ON jobs(company_norm, title_norm);
CREATE INDEX IF NOT EXISTS idx_jobs_lease ON jobs(lease_expires_at);
CREATE INDEX IF NOT EXISTS idx_jobs_worth_it ON jobs(worth_it_score DESC);
CREATE INDEX IF NOT EXISTS idx_jobs_first_seen ON jobs(first_seen_at DESC);

CREATE TABLE IF NOT EXISTS sightings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    source_id TEXT NOT NULL,
    external_key TEXT NOT NULL,
    source_job_id TEXT,
    url TEXT NOT NULL,
    apply_url TEXT,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    seen_count INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'active',
    is_repost INTEGER NOT NULL DEFAULT 0,
    date_posted_seen TEXT,
    content_hash TEXT NOT NULL DEFAULT '',
    raw_json_path TEXT,
    dedupe_confidence REAL NOT NULL DEFAULT 1.0,
    UNIQUE(source_id, external_key)
);

CREATE INDEX IF NOT EXISTS idx_sightings_job ON sightings(job_id);
CREATE INDEX IF NOT EXISTS idx_sightings_status ON sightings(status);

CREATE TABLE IF NOT EXISTS evaluations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    tier TEXT NOT NULL,
    rubric_version TEXT NOT NULL,
    profile_version TEXT NOT NULL,
    policy_version TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT 'unknown',
    input_hash TEXT NOT NULL DEFAULT '',
    scores_json TEXT NOT NULL,
    fit_score REAL NOT NULL,
    worth_it_score REAL NOT NULL,
    scam_risk INTEGER NOT NULL DEFAULT 0,
    ghost_risk INTEGER NOT NULL DEFAULT 0,
    legitimacy_tier TEXT NOT NULL DEFAULT 'likely_legit',
    verdict TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_evaluations_job_tier ON evaluations(job_id, tier, created_at DESC);

CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    application_id INTEGER,
    kind TEXT NOT NULL, -- tailor_plan | cv_html | cv_pdf | cv_docx | cover_html | cover_pdf | cover_docx | apply_pack
    version INTEGER NOT NULL DEFAULT 1,
    template_name TEXT NOT NULL DEFAULT 'student_ats_1p',
    content_hash TEXT NOT NULL,
    file_path TEXT NOT NULL,
    qa_passed INTEGER NOT NULL DEFAULT 0,
    qa_report_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_documents_job_kind ON documents(job_id, kind, version DESC);

CREATE TABLE IF NOT EXISTS applications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    idempotency_key TEXT NOT NULL UNIQUE,
    autonomy_mode TEXT NOT NULL,
    submission_tier TEXT NOT NULL,
    adapter_name TEXT NOT NULL DEFAULT 'human_pack',
    status TEXT NOT NULL DEFAULT 'draft',
    approved_at TEXT,
    approved_by TEXT,
    submitted_at TEXT,
    confirmation_id TEXT,
    cv_document_id INTEGER REFERENCES documents(id),
    cover_document_id INTEGER REFERENCES documents(id),
    docx_document_id INTEGER REFERENCES documents(id),
    tailoring_plan_json TEXT,
    answers_json TEXT,
    pre_submit_screenshot_path TEXT,
    post_submit_screenshot_path TEXT,
    result_json TEXT NOT NULL DEFAULT '{}',
    needs_user_reason TEXT,
    policy_version TEXT NOT NULL DEFAULT '',
    profile_version TEXT NOT NULL DEFAULT '',
    rubric_version TEXT NOT NULL DEFAULT '',
    template_version TEXT NOT NULL DEFAULT 'student_ats_1p',
    outcome_status TEXT,
    outcome_updated_at TEXT,
    lease_owner TEXT,
    lease_expires_at TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_applications_job ON applications(job_id);
CREATE INDEX IF NOT EXISTS idx_applications_status ON applications(status);

CREATE TABLE IF NOT EXISTS outreach (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    application_id INTEGER REFERENCES applications(id) ON DELETE SET NULL,
    channel TEXT NOT NULL DEFAULT 'email', -- email | linkedin_dm | manual
    recipient_role TEXT NOT NULL DEFAULT 'hiring_manager', -- hiring_manager | recruiter | alumni
    recipient_name TEXT,
    recipient_contact TEXT,
    subject TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft', -- draft | approved | sent | replied | skipped
    idempotency_key TEXT UNIQUE,
    sent_at TEXT,
    followup_due_at TEXT,
    followup_sent_at TEXT,
    replied_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_outreach_job ON outreach(job_id);

CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedupe_key TEXT NOT NULL UNIQUE,
    channel TEXT NOT NULL DEFAULT 'telegram',
    severity TEXT NOT NULL DEFAULT 'info', -- info | approval | action_required | error | digest
    job_id INTEGER REFERENCES jobs(id) ON DELETE SET NULL,
    application_id INTEGER REFERENCES applications(id) ON DELETE SET NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    attachments_json TEXT NOT NULL DEFAULT '[]',
    sent_at TEXT,
    error_text TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_outbox_unsent ON outbox(sent_at, created_at);

CREATE TABLE IF NOT EXISTS source_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    ok INTEGER NOT NULL DEFAULT 0,
    fetched_count INTEGER NOT NULL DEFAULT 0,
    new_count INTEGER NOT NULL DEFAULT 0,
    repost_count INTEGER NOT NULL DEFAULT 0,
    rejected_t0_count INTEGER NOT NULL DEFAULT 0,
    http_429_count INTEGER NOT NULL DEFAULT 0,
    latency_ms INTEGER,
    error_text TEXT
);

CREATE INDEX IF NOT EXISTS idx_source_runs_src ON source_runs(source_id, started_at DESC);

CREATE TABLE IF NOT EXISTS metrics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    period_key TEXT NOT NULL, -- e.g. 2026-W53 or 2026-12-31
    dimension TEXT NOT NULL,  -- funnel | source | role_lane | freshness | score_band | template
    bucket TEXT NOT NULL,
    metrics_json TEXT NOT NULL,
    computed_at TEXT NOT NULL,
    UNIQUE(period_key, dimension, bucket)
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    job_id INTEGER REFERENCES jobs(id) ON DELETE SET NULL,
    application_id INTEGER REFERENCES applications(id) ON DELETE SET NULL,
    actor TEXT NOT NULL DEFAULT 'system',
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_type_time ON events(event_type, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_events_job ON events(job_id, created_at DESC);
