"""Tests for submission engine, compliance detectors, adapters, and outbox."""

from __future__ import annotations

import copy
import email
import json
import re
import sys
import types
import uuid
from email import policy
from pathlib import Path
from typing import Any

import pytest
import yaml

from jobsearch.config import RuntimeConfig, load_runtime_config
from jobsearch.db.store import JobStore, utcnow_iso
from jobsearch.notify.outbox import flush_outbox, format_outbox_message
from jobsearch.submit.adapters import (
    AshbyAdapter,
    GreenhouseAdapter,
    HumanPackAdapter,
    LeverAdapter,
    select_adapter,
)
from jobsearch.submit.adapters.base import (
    AdapterResult,
    SubmissionAdapter,
    resolve_chromium_executable,
)
from jobsearch.submit.answer_bank import resolve_form_fields
from jobsearch.submit.detectors import detect_blockers
from jobsearch.submit.email_apply import extract_mailto_address, send_email_application
from jobsearch.submit.worker import run_submission_worker

# ----------------------------------------------------------------------
# Shared fixtures / factories
# ----------------------------------------------------------------------
BASE_PIPELINE: dict[str, Any] = {
    "timezone": "Australia/Sydney",
    "autonomy": {
        "mode": "approval_required",
        "enable_auto_apply_safe_tier": False,
        "safe_tier_allowlist": ["direct_email"],
        "daily_submission_cap": 8,
        "daily_email_outreach_cap": 5,
        "company_cooldown_days": 30,
        "dry_run": True,
    },
    "notifications": {"channel": "telegram"},
    "browser": {"headless": True, "viewport_width": 1280, "viewport_height": 900},
    "email_apply": {
        "smtp_host_env": "JOBSEARCH_SMTP_HOST",
        "smtp_port_env": "JOBSEARCH_SMTP_PORT",
        "smtp_user_env": "JOBSEARCH_SMTP_USER",
        "smtp_pass_env": "JOBSEARCH_SMTP_PASS",
        "from_address_env": "JOBSEARCH_FROM_EMAIL",
    },
}

PROFILE_DATA: dict[str, Any] = {
    "name": "Alex Chen",
    "email": "alex.chen@candidate.test",
    "phone": "+61 400 111 222",
    "city": "Sydney",
    "state": "NSW",
    "country": "Australia",
    "timezone": "Australia/Sydney",
    "linkedin_url": "https://linkedin.com/in/alexchen",
    "github_url": "https://github.com/alexchen",
    "portfolio_url": "https://alexchen.dev",
    "headline": "Bachelor of Commerce (Economics & Data Analytics) student | SQL, Python, Excel, BI",
    "work_rights": "au_citizen_pr",
    "degree_stage": "undergrad",
    "summary_variants": {
        "remote_data_ops_bi": "Commerce student skilled in SQL and Python.",
    },
    "education": [
        {
            "id": "edu_1",
            "degree": "Bachelor of Commerce (Economics & Data Analytics)",
            "institution": "Example University",
            "location": "Sydney, NSW",
            "start_date": "2024",
            "expected_graduation": "2027",
            "relevant_coursework": ["Econometrics & Causal Inference"],
            "honors": [],
        }
    ],
    "experience": [
        {
            "id": "exp_1",
            "company": "Student Analytics Society",
            "role": "Data Analyst Intern",
            "location": "Sydney, NSW",
            "start_date": "2025-02",
            "end_date": "Present",
            "bullets": [
                {
                    "id": "exp_1_b1",
                    "category": "experience",
                    "text": "Cleaned and reconciled weekly operational spreadsheets across 1,200+ records in Excel, cutting reporting turnaround time by 35%.",
                    "tags": ["excel", "reporting"],
                    "metrics": ["1,200+ records"],
                    "source": "candidate_cv",
                }
            ],
        }
    ],
    "projects": [],
    "skills": {
        "Data & Analytics": ["SQL (PostgreSQL, SQLite)", "Python (pandas)", "Power BI"],
        "Business": ["Data Cleaning & QA", "KPI Reporting & Dashboards"],
    },
    "answer_bank": {
        "work_authorization_au": "Australian Citizen / Permanent Resident (unrestricted work rights)",
        "requires_sponsorship": False,
        "availability_hours_per_week": "16-24 hours/week during semester; full-time during breaks",
        "notice_period": "1-2 weeks",
        "expected_hourly_aud": 32,
        "expected_salary_aud_fte": 68000,
        "expected_hourly_usd_remote": 25,
        "willing_to_relocate": False,
        "commute_cities": ["Sydney", "Remote"],
        "custom_answers": {},
    },
    "deal_breakers": ["fee to apply"],
    "excluded_companies": [],
}


def _deep_merge(base: dict[str, Any], overrides: dict[str, Any] | None) -> dict[str, Any]:
    result = copy.deepcopy(base)
    if not overrides:
        return result
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def make_cfg(
    tmp_path: Path,
    *,
    pipeline_overrides: dict[str, Any] | None = None,
    profile_overrides: dict[str, Any] | None = None,
    label: str = "cfg",
) -> RuntimeConfig:
    base = tmp_path / label
    home = base / "home"
    config_dir = base / "config"
    home.mkdir(parents=True, exist_ok=True)
    config_dir.mkdir(parents=True, exist_ok=True)
    pipeline = _deep_merge(BASE_PIPELINE, pipeline_overrides)
    (config_dir / "pipeline.yaml").write_text(yaml.safe_dump(pipeline), encoding="utf-8")
    profile = _deep_merge(PROFILE_DATA, profile_overrides)
    (config_dir / "profile.yaml").write_text(yaml.safe_dump(profile), encoding="utf-8")
    return load_runtime_config(home=home, config_dir=config_dir)


@pytest.fixture
def cfg(tmp_path: Path) -> RuntimeConfig:
    return make_cfg(tmp_path)


@pytest.fixture
def store(cfg: RuntimeConfig) -> JobStore:
    return JobStore(cfg.db_path)


def _norm_company(company: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", company.lower()).strip()


def seed_job(
    store: JobStore,
    *,
    company: str = "Acme Corp",
    title: str = "Data Analyst",
    apply_url: str | None = "mailto:jobs@acme.test",
    canonical_url: str | None = None,
    ats_vendor: str | None = None,
    submission_tier: str = "tier3_human_pack",
    description_md: str = "Analyse data with SQL and Python.",
) -> int:
    canonical_url = canonical_url or f"https://acme.test/jobs/{uuid.uuid4().hex[:8]}"
    key = f"key-{uuid.uuid4().hex}"
    job_id, _is_new, _is_repost = store.upsert_job_and_sighting(
        canonical_key=key,
        canonical_url=canonical_url,
        apply_url=apply_url,
        company=company,
        company_norm=_norm_company(company),
        title=title,
        title_norm=title.lower().strip(),
        location="Sydney, NSW",
        remote_mode="hybrid",
        employment_type="part_time",
        seniority="entry",
        salary_min=None,
        salary_max=None,
        salary_currency="AUD",
        salary_period="yearly",
        posted_at=None,
        deadline_at=None,
        description_md=description_md,
        description_hash=uuid.uuid4().hex,
        language="en",
        ats_vendor=ats_vendor,
        ats_slug=None,
        ats_job_id=None,
        is_direct_employer=True,
        applicant_count=None,
        source_id="test",
        external_key=key,
        source_job_id=None,
        raw_url=canonical_url,
    )
    store.update_job_fields(job_id, submission_tier=submission_tier)
    return job_id


def seed_application(
    store: JobStore,
    job_id: int,
    *,
    status: str = "approved",
    adapter_name: str = "direct_email",
    submission_tier: str = "tier1_email",
    tailoring_plan: dict[str, Any] | None = None,
    answers: dict[str, Any] | None = None,
    cv_document_id: int | None = None,
    docx_document_id: int | None = None,
    cover_document_id: int | None = None,
) -> int:
    app_id, _created = store.create_or_get_application(
        job_id=job_id,
        idempotency_key=f"idem-{uuid.uuid4().hex}",
        autonomy_mode="approval_required",
        submission_tier=submission_tier,
        adapter_name=adapter_name,
        status=status,
        cv_document_id=cv_document_id,
        docx_document_id=docx_document_id,
        cover_document_id=cover_document_id,
        tailoring_plan=tailoring_plan,
        answers=answers,
    )
    return app_id


def write_bytes(path: Path, content: bytes = b"fake-bytes") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


# ----------------------------------------------------------------------
# 1. Detector tests
# ----------------------------------------------------------------------
def test_detect_recaptcha_hcaptcha_turnstile():
    recaptcha = detect_blockers(
        "https://boards.greenhouse.io/acme/jobs/1",
        "Apply now",
        '<div class="g-recaptcha" data-sitekey="abc"></div>',
    )
    assert [b["type"] for b in recaptcha] == ["captcha"]
    assert recaptcha[0]["evidence"]

    recaptcha_enterprise = detect_blockers(
        "https://jobs.lever.co/acme/1/apply",
        "",
        '<script src="https://www.google.com/recaptcha/enterprise.js"></script>',
    )
    assert "captcha" in [b["type"] for b in recaptcha_enterprise]

    hcaptcha = detect_blockers(
        "https://jobs.ashbyhq.com/acme/1/application",
        "",
        '<div class="h-captcha" data-sitekey="abc"></div>',
    )
    assert "captcha" in [b["type"] for b in hcaptcha]

    turnstile = detect_blockers(
        "https://acme.test/apply",
        "",
        '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js"></script>'
        '<div class="cf-turnstile"></div>',
    )
    assert "captcha" in [b["type"] for b in turnstile]


def test_detect_workday_login_wall():
    blockers = detect_blockers(
        "https://acme.myworkdayjobs.com/login",
        "Sign in to apply for this job",
        "<html><form>Workday login</form></html>",
    )
    assert "login_wall" in [b["type"] for b in blockers]


def test_detect_email_otp_and_fee_prompt():
    otp = detect_blockers(
        "https://boards.greenhouse.io/acme/jobs/1",
        "We emailed you a security code. Enter the 8-character code we sent to continue.",
        "",
    )
    assert [b["type"] for b in otp] == ["otp_2fa"]

    fee = detect_blockers(
        "https://acme.test/apply",
        "A non-refundable application fee of $99 is required. Payment required by credit card.",
        "",
    )
    assert "fee_prompt" in [b["type"] for b in fee]

    negated = detect_blockers(
        "https://acme.test/apply",
        "There is no application fee to apply for this role.",
        "",
    )
    assert "fee_prompt" not in [b["type"] for b in negated]


def test_detect_off_domain_redirect_and_clean_page():
    off_domain = detect_blockers(
        "https://secure.evil.example/apply",
        "Continue",
        "<html>Continue</html>",
        expected_domains=["boards.greenhouse.io", "greenhouse.io"],
    )
    assert [b["type"] for b in off_domain] == ["off_domain_redirect"]
    assert "evil.example" in off_domain[0]["reason"]

    allowed = detect_blockers(
        "https://job-boards.greenhouse.io/acme/jobs/1",
        "Submit your application",
        "<html>form</html>",
        expected_domains=["greenhouse.io"],
    )
    assert allowed == []

    allowed_with_url_domain = detect_blockers(
        "https://boards.greenhouse.io/acme/jobs/1",
        "Submit your application",
        "",
        expected_domains=["https://boards.greenhouse.io"],
    )
    assert allowed_with_url_domain == []

    combined = detect_blockers(
        "https://acme-test.myworkdayjobs.com/apply",
        "Sign in to apply. Enter the verification code. Application fee required.",
        '<div class="g-recaptcha"></div>',
        expected_domains=["myworkdayjobs.com"],
    )
    types = {b["type"] for b in combined}
    assert {"captcha", "login_wall", "otp_2fa", "fee_prompt"} <= types


# ----------------------------------------------------------------------
# 2. Answer bank tests
# ----------------------------------------------------------------------
def test_answer_bank_deterministic_mapping(cfg: RuntimeConfig):
    profile = cfg.load_profile()
    fields = [
        {"name": "first_name", "label": "First name", "type": "text"},
        {"name": "last_name", "label": "Last name", "type": "text"},
        {"name": "full_name", "label": "Full name", "type": "text"},
        {"name": "email", "label": "Email", "type": "email"},
        {"name": "phone", "label": "Phone", "type": "tel"},
        {"name": "city", "label": "City", "type": "text"},
        {"name": "location", "label": "Current location", "type": "text"},
        {"name": "linkedin", "label": "LinkedIn profile", "type": "url"},
        {"name": "github", "label": "GitHub URL", "type": "url"},
        {"name": "portfolio", "label": "Portfolio website", "type": "url"},
        {
            "name": "work_authorization",
            "label": "Are you authorized to work in Australia?",
            "type": "text",
        },
        {
            "name": "sponsorship",
            "label": "Will you require visa sponsorship?",
            "type": "select",
        },
        {"name": "notice_period", "label": "Notice period", "type": "text"},
        {"name": "availability", "label": "Availability hours per week", "type": "text"},
        {"name": "hourly_rate", "label": "Expected hourly rate (AUD)", "type": "text"},
        {"name": "annual_salary", "label": "Expected annual salary", "type": "text"},
        {"name": "willing_to_relocate", "label": "Willing to relocate?", "type": "select"},
        {"name": "resume", "label": "Resume", "type": "file"},
        {"name": "csrf_token", "label": "CSRF", "type": "hidden"},
    ]
    answers, unknown = resolve_form_fields(fields, profile)
    assert unknown == []
    assert answers["first_name"] == "Alex"
    assert answers["last_name"] == "Chen"
    assert answers["full_name"] == "Alex Chen"
    assert answers["email"] == "alex.chen@candidate.test"
    assert answers["phone"] == "+61 400 111 222"
    assert answers["city"] == "Sydney"
    assert answers["location"] == "Sydney, NSW"
    assert answers["linkedin"] == "https://linkedin.com/in/alexchen"
    assert answers["github"] == "https://github.com/alexchen"
    assert answers["portfolio"] == "https://alexchen.dev"
    assert "Australian Citizen" in answers["work_authorization"]
    assert answers["sponsorship"] == "No"
    assert answers["notice_period"] == "1-2 weeks"
    assert "16-24" in answers["availability"]
    assert "32" in answers["hourly_rate"] and "hour" in answers["hourly_rate"]
    assert "68000" in answers["annual_salary"] and "year" in answers["annual_salary"]
    assert answers["willing_to_relocate"] == "No"
    assert "resume" not in answers and "csrf_token" not in answers


def test_answer_bank_tailoring_override_and_custom_answers(cfg: RuntimeConfig):
    profile = cfg.load_profile()
    profile.answer_bank.custom_answers = {"how_did_you_hear": "LinkedIn"}
    fields = [
        {"name": "why_company", "label": "Why do you want to work here?", "type": "textarea"},
        {"name": "how_did_you_hear", "label": "How did you hear about us?", "type": "text"},
    ]
    answers, unknown = resolve_form_fields(fields, profile)
    assert "how_did_you_hear" in answers and answers["how_did_you_hear"] == "LinkedIn"
    assert "why_company" not in answers
    assert unknown == ["Why do you want to work here?"]

    answers2, unknown2 = resolve_form_fields(
        fields,
        profile,
        tailoring_answers={"why_company": "I use SQL and Python daily and admire Acme's data culture."},
    )
    assert answers2["why_company"].startswith("I use SQL")
    assert unknown2 == []


def test_answer_bank_never_guesses_legal_eeo_or_unknown(cfg: RuntimeConfig):
    profile = cfg.load_profile()
    fields = [
        {"name": "gender", "label": "What is your gender?", "type": "select"},
        {"name": "veteran", "label": "Are you a protected veteran?", "type": "select"},
        {"name": "disability", "label": "Voluntary self-identification of disability", "type": "select"},
        {"name": "criminal_history", "label": "Have you ever been convicted of a felony?", "type": "radio"},
        {"name": "clearance", "label": "Do you hold a security clearance?", "type": "select"},
        {"name": "background", "label": "Are you willing to undergo a background check?", "type": "radio"},
        {"name": "challenge", "label": "Describe a challenge you overcame", "type": "textarea"},
        {"name": "challenge_dup", "label": "Describe a challenge you overcame", "type": "textarea"},
    ]
    answers, unknown = resolve_form_fields(
        fields,
        profile,
        tailoring_answers={
            "gender": "Prefer not to say",
            "criminal_history": "No",
        },
    )
    assert answers == {}
    labels = [
        "What is your gender?",
        "Are you a protected veteran?",
        "Voluntary self-identification of disability",
        "Have you ever been convicted of a felony?",
        "Do you hold a security clearance?",
        "Are you willing to undergo a background check?",
        "Describe a challenge you overcame",
    ]
    for label in labels:
        assert label in unknown
    # Deduplicated.
    assert unknown.count("Describe a challenge you overcame") == 1


# ----------------------------------------------------------------------
# 3. Email apply tests
# ----------------------------------------------------------------------
class FakeSMTP:
    def __init__(self, *, fail_on_send: bool = False) -> None:
        self.fail_on_send = fail_on_send
        self.ehlo_calls = 0
        self.starttls_calls = 0
        self.logged_in: tuple[str, str] | None = None
        self.sent_messages: list[Any] = []
        self.quit_calls = 0

    def ehlo(self) -> None:
        self.ehlo_calls += 1

    def starttls(self) -> None:
        self.starttls_calls += 1

    def login(self, user: str, password: str) -> None:
        self.logged_in = (user, password)

    def send_message(self, msg: Any) -> None:
        if self.fail_on_send:
            raise TimeoutError("SMTP timeout after DATA")
        self.sent_messages.append(msg)

    def quit(self) -> None:
        self.quit_calls += 1


class FakeSMTPFactory:
    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.calls = 0
        self.instances: list[FakeSMTP] = []

    def __call__(self, *args: Any, **kwargs: Any) -> FakeSMTP:
        self.calls += 1
        instance = FakeSMTP(**self.kwargs)
        instance.connection_args = (args, kwargs)  # type: ignore[attr-defined]
        self.instances.append(instance)
        return instance


def _email_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JOBSEARCH_SMTP_HOST", "smtp.candidate.test")
    monkeypatch.setenv("JOBSEARCH_SMTP_PORT", "587")
    monkeypatch.setenv("JOBSEARCH_SMTP_USER", "alex@candidate.test")
    monkeypatch.setenv("JOBSEARCH_SMTP_PASS", "app-password")
    monkeypatch.setenv("JOBSEARCH_FROM_EMAIL", "alex.chen@candidate.test")


def _seed_email_letters(tmp_path: Path) -> list[Path]:
    cv_pdf = write_bytes(tmp_path / "letters" / "Alex_Chen_CV.pdf", b"%PDF-1.4 fake cv")
    cv_docx = write_bytes(tmp_path / "letters" / "Alex_Chen_CV.docx", b"PK fake docx")
    return [cv_pdf, cv_docx]


def test_extract_mailto_address():
    assert extract_mailto_address("mailto:jobs@acme.test?subject=Application") == "jobs@acme.test"
    assert extract_mailto_address("MAILTO:careers%40acme.test") == "careers@acme.test"
    assert extract_mailto_address("https://acme.test/careers") is None
    assert extract_mailto_address(None) is None
    assert extract_mailto_address("mailto:not-an-email") is None


def test_send_email_dry_run_no_send(cfg: RuntimeConfig, store: JobStore, tmp_path: Path):
    job_id = seed_job(store)
    app_id = seed_application(store, job_id)
    attachments = _seed_email_letters(tmp_path)
    factory = FakeSMTPFactory()

    result = send_email_application(
        cfg,
        store,
        app_id,
        to_email="jobs@acme.test",
        subject="Application: Data Analyst — Alex Chen",
        body="Dear Hiring Team,\n\nI am excited to apply.",
        attachments=attachments,
        dry_run=True,
        smtp_factory=factory,
    )
    assert result["status"] == "dry_run"
    assert result["ok"] is True
    assert result["sent"] is False
    assert result["dry_run"] is True
    assert result["message_id"]
    assert factory.calls == 0
    app = store.get_application(app_id)
    assert app["status"] == "approved"
    assert app["submitted_at"] is None


def test_send_email_real_with_pdf_docx_attachments(
    cfg: RuntimeConfig, store: JobStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _email_env(monkeypatch)
    job_id = seed_job(store)
    app_id = seed_application(store, job_id)
    attachments = _seed_email_letters(tmp_path)
    factory = FakeSMTPFactory()

    result = send_email_application(
        cfg,
        store,
        app_id,
        to_email="jobs@acme.test",
        subject="Application: Data Analyst — Alex Chen",
        body="Dear Hiring Team,\n\nI am excited to apply.",
        attachments=attachments,
        dry_run=False,
        smtp_factory=factory,
    )
    assert result["status"] == "submitted"
    assert result["ok"] is True
    assert result["sent"] is True
    assert result["confirmation_id"] == result["message_id"]
    assert factory.calls == 1
    smtp = factory.instances[0]
    assert smtp.logged_in == ("alex@candidate.test", "app-password")
    assert smtp.quit_calls == 1
    assert len(smtp.sent_messages) == 1

    parsed = email.message_from_bytes(smtp.sent_messages[0].as_bytes(), policy=policy.default)
    assert parsed["To"] == "jobs@acme.test"
    assert parsed["Subject"] == "Application: Data Analyst — Alex Chen"
    attachment_names = [part.get_filename() for part in parsed.iter_attachments()]
    assert "Alex_Chen_CV.pdf" in attachment_names
    assert "Alex_Chen_CV.docx" in attachment_names

    app = store.get_application(app_id)
    assert app["status"] == "submitted"
    assert app["submitted_at"] is not None
    assert app["confirmation_id"] == result["confirmation_id"]
    with store.read_conn() as conn:
        events = [
            r["event_type"]
            for r in conn.execute(
                "SELECT event_type FROM events WHERE application_id = ? ORDER BY id", (app_id,)
            ).fetchall()
        ]
    assert "submission.email.sent" in events


def test_send_email_double_send_guard(cfg: RuntimeConfig, store: JobStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _email_env(monkeypatch)
    job_id = seed_job(store)
    app_id = seed_application(store, job_id)
    attachments = _seed_email_letters(tmp_path)
    factory = FakeSMTPFactory()

    first = send_email_application(
        cfg, store, app_id, to_email="jobs@acme.test", subject="Hi", body="Body",
        attachments=attachments, dry_run=False, smtp_factory=factory,
    )
    assert first["status"] == "submitted"
    factory.calls = 0  # reset counter to make the guard explicit
    second = send_email_application(
        cfg, store, app_id, to_email="jobs@acme.test", subject="Hi", body="Body",
        attachments=attachments, dry_run=False, smtp_factory=factory,
    )
    assert second["status"] == "blocked"
    assert second["reason"] == "already_submitted"
    assert factory.calls == 0


def test_send_email_daily_cap_enforced(cfg: RuntimeConfig, store: JobStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _email_env(monkeypatch)
    capped_cfg = make_cfg(tmp_path, pipeline_overrides={"autonomy": {"daily_submission_cap": 1}}, label="cap")
    capped_store = JobStore(capped_cfg.db_path)
    other_job = seed_job(capped_store, company="Other Co", apply_url="mailto:jobs@other.test")
    filled_app = seed_application(capped_store, other_job)
    capped_store.update_application(filled_app, status="submitted", submitted_at=utcnow_iso())

    job_id = seed_job(capped_store)
    app_id = seed_application(capped_store, job_id)
    attachments = _seed_email_letters(tmp_path)
    factory = FakeSMTPFactory()
    result = send_email_application(
        capped_cfg, capped_store, app_id, to_email="jobs@acme.test", subject="Hi", body="Body",
        attachments=attachments, dry_run=False, smtp_factory=factory,
    )
    assert result["status"] == "blocked"
    assert result["reason"] == "daily_cap"
    assert factory.calls == 0


def test_send_email_company_cooldown_enforced(cfg: RuntimeConfig, store: JobStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _email_env(monkeypatch)
    prior_job = seed_job(store, company="Acme Corp", title="Prior Role", apply_url="mailto:jobs@acme.test")
    prior_app = seed_application(store, prior_job)
    store.update_application(prior_app, status="submitted", submitted_at=utcnow_iso())

    new_job = seed_job(store, company="Acme Corp", title="Another Role", apply_url="mailto:jobs@acme.test")
    new_app = seed_application(store, new_job)
    attachments = _seed_email_letters(tmp_path)
    factory = FakeSMTPFactory()
    result = send_email_application(
        cfg, store, new_app, to_email="jobs@acme.test", subject="Hi", body="Body",
        attachments=attachments, dry_run=False, smtp_factory=factory,
    )
    assert result["status"] == "blocked"
    assert result["reason"] == "company_cooldown"
    assert factory.calls == 0


def test_send_email_kill_switch_blocks(cfg: RuntimeConfig, store: JobStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _email_env(monkeypatch)
    job_id = seed_job(store)
    app_id = seed_application(store, job_id)
    attachments = _seed_email_letters(tmp_path)
    factory = FakeSMTPFactory()
    store.set_paused(True, reason="test kill switch")
    result = send_email_application(
        cfg, store, app_id, to_email="jobs@acme.test", subject="Hi", body="Body",
        attachments=attachments, dry_run=False, smtp_factory=factory,
    )
    assert result["status"] == "blocked"
    assert result["reason"] == "paused"
    assert factory.calls == 0


def test_send_email_suppression_list_blocks(cfg: RuntimeConfig, store: JobStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _email_env(monkeypatch)
    job_id = seed_job(store)
    app_id = seed_application(store, job_id)
    attachments = _seed_email_letters(tmp_path)
    factory = FakeSMTPFactory()

    store.set_kv("suppressed_emails", ["jobs@acme.test"])
    exact = send_email_application(
        cfg, store, app_id, to_email="jobs@acme.test", subject="Hi", body="Body",
        attachments=attachments, dry_run=False, smtp_factory=factory,
    )
    assert exact["status"] == "blocked" and exact["reason"] == "suppressed"

    store.set_kv("suppressed_emails", ["@acme.test"])
    domain = send_email_application(
        cfg, store, app_id, to_email="careers@acme.test", subject="Hi", body="Body",
        attachments=attachments, dry_run=False, smtp_factory=factory,
    )
    assert domain["status"] == "blocked" and domain["reason"] == "suppressed"
    assert factory.calls == 0


def test_send_email_profile_placeholders_and_missing_attachments(tmp_path: Path):
    placeholder_cfg = make_cfg(tmp_path, profile_overrides={"email": "example@example.com"}, label="placeholder")
    placeholder_store = JobStore(placeholder_cfg.db_path)
    job_id = seed_job(placeholder_store)
    app_id = seed_application(placeholder_store, job_id)
    attachments = _seed_email_letters(tmp_path)
    factory = FakeSMTPFactory()
    result = send_email_application(
        placeholder_cfg, placeholder_store, app_id, to_email="jobs@acme.test", subject="Hi",
        body="Body", attachments=attachments, dry_run=False, smtp_factory=factory,
    )
    assert result["status"] == "blocked"
    assert result["reason"] == "profile_placeholders"
    assert factory.calls == 0

    clean_cfg = make_cfg(tmp_path, label="clean-missing")
    clean_store = JobStore(clean_cfg.db_path)
    job_id2 = seed_job(clean_store)
    app_id2 = seed_application(clean_store, job_id2)
    missing = send_email_application(
        clean_cfg, clean_store, app_id2, to_email="jobs@acme.test", subject="Hi", body="Body",
        attachments=[tmp_path / "does-not-exist.pdf"], dry_run=False, smtp_factory=factory,
    )
    assert missing["status"] == "blocked"
    assert missing["reason"] == "missing_attachments"
    assert factory.calls == 0


def test_send_email_post_send_error_outcome_unknown_no_retry(
    cfg: RuntimeConfig, store: JobStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _email_env(monkeypatch)
    job_id = seed_job(store)
    app_id = seed_application(store, job_id)
    attachments = _seed_email_letters(tmp_path)
    factory = FakeSMTPFactory(fail_on_send=True)

    result = send_email_application(
        cfg, store, app_id, to_email="jobs@acme.test", subject="Hi", body="Body",
        attachments=attachments, dry_run=False, smtp_factory=factory,
    )
    assert result["status"] == "outcome_unknown"
    assert result["ok"] is False
    assert result["sent"] is False
    assert result["needs_user"] is True
    assert factory.calls == 1

    app = store.get_application(app_id)
    assert app["status"] == "outcome_unknown"
    assert app["needs_user_reason"]
    assert "do not" in app["needs_user_reason"].lower() or "verify" in app["needs_user_reason"].lower()
    assert store.get_job(job_id)["pipeline_state"] == "needs_user"
    with store.read_conn() as conn:
        prior = conn.execute(
            "SELECT id FROM events WHERE application_id = ? AND event_type = 'submission.email.outcome_unknown'",
            (app_id,),
        ).fetchone()
    assert prior is not None

    retry = send_email_application(
        cfg, store, app_id, to_email="jobs@acme.test", subject="Hi", body="Body",
        attachments=attachments, dry_run=False, smtp_factory=factory,
    )
    assert retry["status"] == "blocked"
    assert retry["reason"] == "already_submitted"
    assert factory.calls == 1


# ----------------------------------------------------------------------
# 4. Fake Playwright objects for Tier 2 adapter tests
# ----------------------------------------------------------------------
class FakeOption:
    def __init__(self, page: "FakePage", text: str, value: str, target: "FakeElement") -> None:
        self.page = page
        self.text = text
        self.value = value
        self.target = target
        self.clicked = 0

    def inner_text(self) -> str:
        return self.text

    def text_content(self) -> str:
        return self.text

    def click(self) -> None:
        self.clicked += 1
        self.target.value = self.value
        self.target.actions.append(("option_click", self.value))


class FakeLabel:
    def __init__(self, text: str) -> None:
        self.text = text

    def inner_text(self) -> str:
        return self.text

    def text_content(self) -> str:
        return self.text


class FakeElement:
    def __init__(
        self,
        *,
        id: str = "",
        name: str = "",
        type: str = "text",
        label: str = "",
        value: str = "",
        options: list[str] | None = None,
        sequential_only: bool = False,
        corrupt_read: bool = False,
        react_select: bool = False,
    ) -> None:
        self.id = id
        self.name = name
        self.type = type
        self.label = label
        self.value = value
        self.options = options or []
        self.sequential_only = sequential_only
        self.corrupt_read = corrupt_read
        self.react_select = react_select
        self.actions: list[Any] = []
        self.uploaded_files: list[Any] = []
        self.blurred = 0
        self.checked = False
        self.tag = "select" if type == "select" else ("textarea" if type == "textarea" else "input")

    def as_form_field(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "label": self.label,
            "type": self.type,
            "tag": self.tag,
            "placeholder": "",
            "autocomplete": "",
            "required": False,
            "options": list(self.options),
            "react_select": self.react_select,
        }


class FakeLocator:
    def __init__(self, page: "FakePage", elements: list[Any], selector: str = "") -> None:
        self.page = page
        self.elements = list(elements)
        self.selector = selector

    def count(self) -> int:
        return len(self.elements)

    @property
    def first(self) -> "FakeLocator":
        return FakeLocator(self.page, self.elements[:1], self.selector)

    def nth(self, index: int) -> "FakeLocator":
        if 0 <= index < len(self.elements):
            return FakeLocator(self.page, [self.elements[index]], self.selector)
        return FakeLocator(self.page, [], self.selector)

    def _single(self) -> Any:
        if not self.elements:
            raise AssertionError(f"No elements matched selector {self.selector!r}")
        return self.elements[0]

    def fill(self, value: Any, **kwargs: Any) -> None:
        el = self._single()
        if isinstance(el, FakeElement) and el.sequential_only:
            raise RuntimeError("This React-Select input only accepts typed input")
        el.value = str(value)
        el.actions.append(("fill", str(value)))

    def press_sequentially(self, text: str, **kwargs: Any) -> None:
        el = self._single()
        el.actions.append(("press_sequentially", str(text)))
        for ch in str(text):
            el.actions.append(("key", ch))
        if isinstance(el, FakeElement) and el.react_select:
            # Selected value is applied when the matching option is clicked.
            return
        el.value = str(text)

    def type(self, text: str, **kwargs: Any) -> None:
        el = self._single()
        if isinstance(el, FakeElement) and el.sequential_only and not el.react_select:
            raise RuntimeError("typing unsupported")
        el.actions.append(("type", str(text)))
        for ch in str(text):
            el.actions.append(("key", ch))
        if isinstance(el, FakeElement) and el.react_select:
            return
        el.value = str(text)

    def press(self, key: str) -> None:
        el = self._single()
        el.actions.append(("press", key))
        if key == "Tab":
            el.blurred += 1

    def blur(self) -> None:
        el = self._single()
        if isinstance(el, FakeElement):
            el.blurred += 1
            el.actions.append(("blur",))

    def click(self) -> None:
        el = self._single()
        if isinstance(el, FakeElement):
            el.actions.append(("click",))
            if el.type in {"checkbox", "radio"}:
                self.page.checkbox_clicks.append((el.id, el.name, el.label))
            if el.react_select:
                self.page.react_target = el
        elif isinstance(el, FakeOption):
            el.click()

    def check(self) -> None:
        el = self._single()
        el.actions.append(("check",))
        if isinstance(el, FakeElement) and el.type in {"checkbox", "radio"}:
            el.checked = True
            self.page.checkbox_clicks.append((el.id, el.name, el.label))

    def uncheck(self) -> None:
        el = self._single()
        el.actions.append(("uncheck",))
        if isinstance(el, FakeElement):
            el.checked = False

    def input_value(self) -> str:
        el = self._single()
        if isinstance(el, FakeElement):
            if el.corrupt_read:
                return "corrupted@wrong.test"
            return str(el.value)
        return ""

    def get_attribute(self, name: str) -> str | None:
        el = self._single()
        if isinstance(el, FakeElement):
            attrs = {
                "id": el.id,
                "name": el.name,
                "type": el.type,
                "aria-label": el.label,
                "value": el.value,
            }
            return attrs.get(name)
        if isinstance(el, FakeOption):
            return {"value": el.value, "role": "option"}.get(name)
        return None

    def inner_text(self) -> str:
        el = self._single()
        if isinstance(el, FakeElement):
            return el.label or el.value or el.name or el.id
        return el.inner_text()

    def text_content(self) -> str:
        return self.inner_text()

    def select_option(self, value: Any = None, label: Any = None, **kwargs: Any) -> None:
        el = self._single()
        wanted = label if label is not None else value
        chosen = str(wanted)
        if el.options:
            for opt in el.options:
                if str(opt).lower() == str(wanted).lower():
                    chosen = str(opt)
                    break
        el.value = chosen
        el.actions.append(("select_option", chosen))

    def set_input_files(self, files: Any) -> None:
        el = self._single()
        el.uploaded_files.append(files)
        el.actions.append(("set_input_files", str(files)))


class FakePage:
    def __init__(
        self,
        *,
        url: str = "",
        html: str = "",
        text: str = "",
        fields: list[FakeElement] | None = None,
        frames: list["FakePage"] | None = None,
        redirect_url: str | None = None,
    ) -> None:
        self.url = url
        self.html = html
        self.text = text
        self.fields: list[FakeElement] = fields or []
        self.form_fields = [f.as_form_field() for f in self.fields]
        self.frames: list[FakePage] = frames or []
        self.redirect_url = redirect_url
        self.visited_urls: list[str] = []
        self.screenshots: list[str] = []
        self.checkbox_clicks: list[tuple[str, str, str]] = []
        self.react_options: list[FakeOption] = []
        self.react_target: FakeElement | None = None
        for field in self.fields:
            if field.react_select:
                for opt in field.options:
                    self.react_options.append(FakeOption(self, opt, opt, field))

    def goto(self, url: str, **kwargs: Any) -> None:
        self.visited_urls.append(url)
        self.goto_kwargs = dict(kwargs)
        self.url = self.redirect_url or url

    def content(self) -> str:
        return self.html

    def inner_text(self, selector: str = "body") -> str:
        return self.text or self.html

    def screenshot(self, path: str | None = None, **kwargs: Any) -> bytes:
        if path:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_bytes(b"\x89PNG\r\n\x1a\nfake-screenshot")
            self.screenshots.append(path)
        return b""

    def _match_selector(self, el: Any, selector: str) -> bool:
        selector = selector.strip()
        if not isinstance(el, FakeElement):
            return False
        if selector.startswith("#"):
            match = re.match(r"#([A-Za-z0-9_-]+)", selector)
            if match:
                return el.id == match.group(1)
            return False
        name_match = re.search(r"\[name=[\"']([^\"']+)[\"']\]", selector)
        if name_match:
            return el.name == name_match.group(1)
        type_match = re.search(r"\[type=[\"']?([A-Za-z-]+)[\"']?\]", selector)
        if type_match:
            return el.type == type_match.group(1).lower()
        if selector in {"input", "select", "textarea"}:
            return el.tag == selector
        return False

    def locator(self, selector: str) -> FakeLocator:
        stripped = selector.strip()
        if "option" in stripped and (
            stripped.startswith(".") or "[role" in stripped or "[class*=" in stripped
        ):
            return FakeLocator(self, self.react_options, selector)
        if stripped.startswith("label[for="):
            match = re.match(r"label\[for=[\"']([^\"']+)[\"']\]", stripped)
            if match:
                field = next((f for f in self.fields if f.id == match.group(1)), None)
                if field:
                    return FakeLocator(self, [FakeLabel(field.label)], selector)
            return FakeLocator(self, [], selector)
        parts = [p.strip() for p in stripped.split(",") if p.strip()]
        matched: list[FakeElement] = []
        for part in parts:
            for field in self.fields:
                if field not in matched and self._match_selector(field, part):
                    matched.append(field)
        return FakeLocator(self, matched, selector)


# ----------------------------------------------------------------------
# 5. Tier 2 adapter tests
# ----------------------------------------------------------------------
def _greenhouse_page() -> FakePage:
    fields = [
        FakeElement(id="first_name", name="first_name", type="text", label="First name"),
        FakeElement(id="last_name", name="last_name", type="text", label="Last name"),
        FakeElement(id="email", name="email", type="email", label="Email"),
        FakeElement(id="phone", name="phone", type="tel", label="Phone"),
        FakeElement(id="location", name="location", type="text", label="Location"),
        FakeElement(
            id="work_authorization",
            name="work_authorization",
            type="text",
            label="Work authorization",
            react_select=True,
            sequential_only=True,
            options=["Australian Citizen / Permanent Resident (unrestricted work rights)"],
        ),
        FakeElement(id="resume", name="resume", type="file", label="Resume"),
    ]
    return FakePage(
        url="https://boards.greenhouse.io/acme/jobs/1",
        html="<form id='application-form'><div class='g-recaptcha-invisible'></div></form>",
        text="Apply for Data Analyst",
        fields=fields,
    )


def test_select_adapter_routing():
    assert select_adapter({"apply_url": "mailto:jobs@acme.test"}) == "direct_email"
    assert select_adapter({"apply_url": "https://boards.greenhouse.io/acme/jobs/1"}) == "greenhouse"
    assert select_adapter({"apply_url": "https://jobs.lever.co/acme/123/apply"}) == "lever"
    assert select_adapter({"apply_url": "https://jobs.ashbyhq.com/acme/123/application"}) == "ashby"
    assert select_adapter({"apply_url": "https://acme.myworkdayjobs.com/en-US/External/job/1"}) == "human_pack"
    assert select_adapter({"apply_url": "https://www.seek.com.au/job/123"}) == "human_pack"
    assert select_adapter({"apply_url": "https://www.linkedin.com/jobs/view/123"}) == "human_pack"
    assert select_adapter({"apply_url": "https://acme.test/careers/apply", "ats_vendor": "greenhouse"}) == "greenhouse"
    assert select_adapter({"apply_url": "https://acme.test/careers/apply", "ats_vendor": "lever"}) == "lever"
    assert select_adapter({"apply_url": "https://acme.test/careers/apply", "ats_vendor": "ashby"}) == "ashby"


def test_greenhouse_prefill_react_select_readback_and_upload(cfg: RuntimeConfig, store: JobStore, tmp_path: Path):
    job_id = seed_job(
        store,
        apply_url="https://boards.greenhouse.io/acme/jobs/1",
        canonical_url="https://boards.greenhouse.io/acme/jobs/1",
        ats_vendor="greenhouse",
        submission_tier="tier2_ats_prefill",
    )
    job = store.get_job(job_id)
    app_id = seed_application(
        store, job_id, status="approved", adapter_name="greenhouse", submission_tier="tier2_ats_prefill"
    )
    application = store.get_application(app_id)
    cv_pdf = write_bytes(tmp_path / "cv.pdf", b"%PDF-1.4 fake")
    page = _greenhouse_page()
    # Remove the recaptcha marker for the clean prefill case.
    page.html = "<form id='application-form'></form>"
    adapter = GreenhouseAdapter(cfg, store, cfg.load_profile(), dry_run=False, page_factory=lambda url: page)

    result = adapter.run(job, application, documents={"cv_pdf": str(cv_pdf)})
    assert result.status == "prefilled", result.notes
    assert result.blockers == []
    assert result.readback_mismatches == []
    assert result.unknown_questions == []
    assert result.post_submit_screenshot is None
    assert result.pre_submit_screenshot is not None
    assert Path(result.pre_submit_screenshot).is_file()
    assert page.visited_urls == ["https://boards.greenhouse.io/acme/jobs/1"]

    by_id = {f.id: f for f in page.fields}
    assert by_id["first_name"].value == "Alex"
    assert by_id["last_name"].value == "Chen"
    assert by_id["email"].value == "alex.chen@candidate.test"
    assert by_id["phone"].value == "+61 400 111 222"
    assert by_id["location"].value == "Sydney, NSW"
    assert by_id["work_authorization"].value.startswith("Australian Citizen")
    react_actions = by_id["work_authorization"].actions
    assert any(a[0] == "press_sequentially" for a in react_actions)
    assert any(a[0] == "key" for a in react_actions)
    assert any(a[0] == "option_click" for a in react_actions)
    assert by_id["resume"].uploaded_files
    assert str(cv_pdf) in str(by_id["resume"].uploaded_files[0])
    # Never clicks any submit button (we did not add one; ensure no page-level checkboxes either).
    assert page.checkbox_clicks == []


def test_greenhouse_embedded_iframe_prefill(cfg: RuntimeConfig, store: JobStore, tmp_path: Path):
    frame = FakePage(
        url="https://boards.greenhouse.io/embed/job_app?token=1",
        html="<form></form>",
        text="Embedded application",
        fields=[
            FakeElement(id="first_name", name="first_name", type="text", label="First name"),
            FakeElement(id="last_name", name="last_name", type="text", label="Last name"),
            FakeElement(id="email", name="email", type="email", label="Email"),
            FakeElement(id="resume", name="resume", type="file", label="Resume"),
        ],
    )
    outer = FakePage(
        url="https://boards.greenhouse.io/embed/job_app?for=acme",
        html="<iframe id='grnhse_iframe' src='https://boards.greenhouse.io/embed/job_app'></iframe>",
        text="Careers",
        frames=[frame],
    )
    job_id = seed_job(
        store,
        apply_url="https://boards.greenhouse.io/embed/job_app?for=acme&gh_jid=1",
        canonical_url="https://boards.greenhouse.io/embed/job_app?for=acme&gh_jid=1",
        ats_vendor="greenhouse",
    )
    job = store.get_job(job_id)
    app_id = seed_application(store, job_id, adapter_name="greenhouse", submission_tier="tier2_ats_prefill")
    cv_pdf = write_bytes(tmp_path / "cv.pdf", b"%PDF")
    adapter = GreenhouseAdapter(cfg, store, cfg.load_profile(), dry_run=False, page_factory=lambda url: outer)
    result = adapter.run(job, store.get_application(app_id), documents={"cv_pdf": str(cv_pdf)})
    assert result.status == "prefilled", result.notes
    assert {f.id: f.value for f in frame.fields}["email"] == "alex.chen@candidate.test"
    assert frame.fields[-1].uploaded_files


def test_greenhouse_captcha_and_otp_handoff(cfg: RuntimeConfig, store: JobStore):
    job_id = seed_job(
        store,
        apply_url="https://boards.greenhouse.io/acme/jobs/1",
        canonical_url="https://boards.greenhouse.io/acme/jobs/1",
        ats_vendor="greenhouse",
    )
    job = store.get_job(job_id)
    app_id = seed_application(store, job_id, adapter_name="greenhouse", submission_tier="tier2_ats_prefill")
    application = store.get_application(app_id)

    captcha_page = _greenhouse_page()
    adapter = GreenhouseAdapter(cfg, store, cfg.load_profile(), dry_run=False, page_factory=lambda url: captcha_page)
    result = adapter.run(job, application)
    assert result.status == "needs_user"
    assert any(b["type"] == "captcha" for b in result.blockers)
    assert result.pre_submit_screenshot and Path(result.pre_submit_screenshot).is_file()
    for field in captcha_page.fields:
        assert field.actions == []  # Nothing filled once blocker detected.

    otp_page = _greenhouse_page()
    otp_page.html = "<form></form>"
    otp_page.text = "Enter the 8-character code we emailed you to continue"
    adapter2 = GreenhouseAdapter(cfg, store, cfg.load_profile(), dry_run=False, page_factory=lambda url: otp_page)
    result2 = adapter2.run(job, application)
    assert result2.status == "needs_user"
    assert any(b["type"] == "otp_2fa" for b in result2.blockers)
    assert all(f.actions == [] for f in otp_page.fields)


def test_greenhouse_readback_mismatch_detected(cfg: RuntimeConfig, store: JobStore):
    job_id = seed_job(
        store,
        apply_url="https://boards.greenhouse.io/acme/jobs/1",
        canonical_url="https://boards.greenhouse.io/acme/jobs/1",
        ats_vendor="greenhouse",
    )
    job = store.get_job(job_id)
    app_id = seed_application(store, job_id, adapter_name="greenhouse", submission_tier="tier2_ats_prefill")
    page = _greenhouse_page()
    page.html = "<form></form>"
    email_field = next(f for f in page.fields if f.id == "email")
    email_field.corrupt_read = True
    adapter = GreenhouseAdapter(cfg, store, cfg.load_profile(), dry_run=False, page_factory=lambda url: page)
    result = adapter.run(job, store.get_application(app_id))
    assert result.status == "needs_user"
    assert any("email" in m for m in result.readback_mismatches)
    assert result.pre_submit_screenshot is not None


def test_lever_skips_checkboxes_and_never_clicks(cfg: RuntimeConfig, store: JobStore, tmp_path: Path):
    fields = [
        FakeElement(id="name", name="name", type="text", label="Full name"),
        FakeElement(id="email", name="email", type="email", label="Email"),
        FakeElement(id="phone", name="phone", type="tel", label="Phone"),
        FakeElement(id="resume", name="resume", type="file", label="Resume"),
        FakeElement(
            id="cb_privacy",
            name="cb_privacy",
            type="checkbox",
            label="I agree to the privacy policy",
        ),
        FakeElement(
            id="cb_relocate",
            name="willing_to_relocate",
            type="checkbox",
            label="Are you willing to relocate?",
        ),
    ]
    page = FakePage(
        url="https://jobs.lever.co/acme/123/apply",
        html="<form><input type='checkbox' id='cb_privacy'></form>",
        text="Apply to Acme",
        fields=fields,
    )
    job_id = seed_job(
        store,
        apply_url="https://jobs.lever.co/acme/123/apply",
        canonical_url="https://jobs.lever.co/acme/123/apply",
        ats_vendor="lever",
        submission_tier="tier2_ats_prefill",
    )
    job = store.get_job(job_id)
    app_id = seed_application(store, job_id, adapter_name="lever", submission_tier="tier2_ats_prefill")
    cv_pdf = write_bytes(tmp_path / "cv.pdf", b"%PDF")
    adapter = LeverAdapter(cfg, store, cfg.load_profile(), dry_run=False, page_factory=lambda url: page)
    result = adapter.run(job, store.get_application(app_id), documents={"cv_pdf": str(cv_pdf)})
    assert result.status == "prefilled", result.notes
    assert result.readback_mismatches == []
    assert page.checkbox_clicks == []
    privacy = next(f for f in fields if f.id == "cb_privacy")
    relocate = next(f for f in fields if f.id == "cb_relocate")
    assert privacy.actions == []
    assert relocate.actions == []
    assert privacy.checked is False and relocate.checked is False
    assert "Skipped checkbox" in result.notes
    assert "I agree to the privacy policy" in result.notes
    assert "human confirm" in result.notes
    assert "Are you willing to relocate?" in result.notes
    assert "recommended: No" in result.notes
    by_id = {f.id: f for f in fields}
    assert by_id["name"].value == "Alex Chen"
    assert by_id["email"].value == "alex.chen@candidate.test"
    assert by_id["resume"].uploaded_files


def test_lever_hcaptcha_handoff_without_checkbox_interaction(cfg: RuntimeConfig, store: JobStore):
    page = FakePage(
        url="https://jobs.lever.co/acme/123/apply",
        html="<div class='h-captcha' data-sitekey='x'></div>",
        text="Apply now",
        fields=[
            FakeElement(id="name", name="name", type="text", label="Full name"),
            FakeElement(id="cb1", name="cb1", type="checkbox", label="I agree"),
        ],
    )
    job_id = seed_job(
        store,
        apply_url="https://jobs.lever.co/acme/123/apply",
        canonical_url="https://jobs.lever.co/acme/123/apply",
        ats_vendor="lever",
    )
    job = store.get_job(job_id)
    app_id = seed_application(store, job_id, adapter_name="lever", submission_tier="tier2_ats_prefill")
    adapter = LeverAdapter(cfg, store, cfg.load_profile(), dry_run=False, page_factory=lambda url: page)
    result = adapter.run(job, store.get_application(app_id))
    assert result.status == "needs_user"
    assert any(b["type"] == "captcha" for b in result.blockers)
    assert page.checkbox_clicks == []
    assert all(f.actions == [] for f in page.fields)
    assert result.pre_submit_screenshot is not None


def test_ashby_duplicate_company_skips_before_browser(cfg: RuntimeConfig, store: JobStore):
    prior_job = seed_job(store, company="Ashby Co", title="Earlier Role")
    prior_app = seed_application(store, prior_job, adapter_name="human_pack", submission_tier="tier3_human_pack")
    store.update_application(prior_app, status="submitted", submitted_at=utcnow_iso())

    job_id = seed_job(
        store,
        company="Ashby Co",
        title="Later Role",
        apply_url="https://jobs.ashbyhq.com/ashbyco/123/application",
        canonical_url="https://jobs.ashbyhq.com/ashbyco/123/application",
        ats_vendor="ashby",
    )
    job = store.get_job(job_id)
    called: list[str] = []

    def factory(url: str) -> FakePage:
        called.append(url)
        return FakePage(url=url)

    adapter = AshbyAdapter(cfg, store, cfg.load_profile(), dry_run=False, page_factory=factory)
    result = adapter.run(job, None)
    assert result.status == "skipped"
    assert "Duplicate company application history" in result.notes
    assert called == []


def test_ashby_prefill_sequential_blur_readback_and_upload(cfg: RuntimeConfig, store: JobStore, tmp_path: Path):
    fields = [
        FakeElement(id="_systemfield_name", name="_systemfield_name", type="text", label="Full name"),
        FakeElement(id="_systemfield_email", name="_systemfield_email", type="email", label="Email"),
        FakeElement(id="_systemfield_phone", name="_systemfield_phone", type="tel", label="Phone"),
        FakeElement(id="_systemfield_resume", name="_systemfield_resume", type="file", label="Resume"),
    ]
    page = FakePage(
        url="https://jobs.ashbyhq.com/ashbyco/123/application",
        html="<form></form>",
        text="Apply at Ashby Co",
        fields=fields,
    )
    job_id = seed_job(
        store,
        company="Ashby Co",
        apply_url="https://jobs.ashbyhq.com/ashbyco/123/application",
        canonical_url="https://jobs.ashbyhq.com/ashbyco/123/application",
        ats_vendor="ashby",
        submission_tier="tier2_ats_prefill",
    )
    job = store.get_job(job_id)
    app_id = seed_application(store, job_id, adapter_name="ashby", submission_tier="tier2_ats_prefill")
    cv_pdf = write_bytes(tmp_path / "cv.pdf", b"%PDF")
    adapter = AshbyAdapter(cfg, store, cfg.load_profile(), dry_run=False, page_factory=lambda url: page)
    result = adapter.run(job, store.get_application(app_id), documents={"cv_pdf": str(cv_pdf)})
    assert result.status == "prefilled", result.notes
    by_id = {f.id: f for f in fields}
    assert by_id["_systemfield_name"].value == "Alex Chen"
    assert by_id["_systemfield_email"].value == "alex.chen@candidate.test"
    assert by_id["_systemfield_phone"].value == "+61 400 111 222"
    # Blur fired for each filled React input.
    for fid in ("_systemfield_name", "_systemfield_email", "_systemfield_phone"):
        assert by_id[fid].blurred >= 1
    assert by_id["_systemfield_resume"].uploaded_files
    assert result.pre_submit_screenshot and Path(result.pre_submit_screenshot).is_file()


def test_ashby_readback_mismatch_and_blocker(cfg: RuntimeConfig, store: JobStore):
    job_id = seed_job(
        store,
        company="Ashby Co",
        apply_url="https://jobs.ashbyhq.com/ashbyco/123/application",
        canonical_url="https://jobs.ashbyhq.com/ashbyco/123/application",
        ats_vendor="ashby",
    )
    job = store.get_job(job_id)
    app_id = seed_application(store, job_id, adapter_name="ashby", submission_tier="tier2_ats_prefill")
    fields = [
        FakeElement(id="_systemfield_name", name="_systemfield_name", type="text", label="Full name"),
        FakeElement(
            id="_systemfield_email",
            name="_systemfield_email",
            type="email",
            label="Email",
            corrupt_read=True,
        ),
    ]
    page = FakePage(
        url="https://jobs.ashbyhq.com/ashbyco/123/application",
        html="<form></form>",
        fields=fields,
    )
    adapter = AshbyAdapter(cfg, store, cfg.load_profile(), dry_run=False, page_factory=lambda url: page)
    result = adapter.run(job, store.get_application(app_id))
    assert result.status == "needs_user"
    assert any("_systemfield_email" in m or "Email" in m for m in result.readback_mismatches)

    captcha_page = FakePage(
        url="https://jobs.ashbyhq.com/ashbyco/123/application",
        html="<div class='cf-turnstile'></div>",
        fields=fields,
    )
    adapter2 = AshbyAdapter(cfg, store, cfg.load_profile(), dry_run=False, page_factory=lambda url: captcha_page)
    result2 = adapter2.run(job, store.get_application(app_id))
    assert result2.status == "needs_user"
    assert any(b["type"] == "captcha" for b in result2.blockers)


# ----------------------------------------------------------------------
# 6. Tier 3 human pack tests
# ----------------------------------------------------------------------
def test_human_pack_generation_contains_required_sections(cfg: RuntimeConfig, store: JobStore, tmp_path: Path):
    job_id = seed_job(
        store,
        company="Big Corp",
        title="Junior Data Analyst",
        apply_url="https://bigcorp.myworkdayjobs.com/en-US/External/job/123",
        canonical_url="https://bigcorp.test/jobs/123",
        ats_vendor="workday",
        submission_tier="tier3_human_pack",
    )
    store.update_job_fields(
        job_id,
        fit_score=84.0,
        worth_it_score=78.5,
        fit_verdict="apply_now",
        legitimacy_tier="verified",
    )
    store.insert_evaluation(
        job_id=job_id,
        tier="tier2",
        rubric_version="r1",
        profile_version="p1",
        policy_version="pol1",
        model="test",
        input_hash="hash",
        scores={
            "summary_one_liner": "Strong SQL/Python fit for junior analytics role.",
            "strengths": ["SQL", "Python", "Excel"],
            "honest_gaps": ["No formal full-time BI experience yet."],
        },
        fit_score=84.0,
        worth_it_score=78.5,
        scam_risk=2,
        ghost_risk=5,
        legitimacy_tier="verified",
        verdict="apply_now",
    )
    cv_pdf = write_bytes(tmp_path / "out" / "cv.pdf", b"%PDF cv")
    cv_docx = write_bytes(tmp_path / "out" / "cv.docx", b"PK cv")
    cover_pdf = write_bytes(tmp_path / "out" / "cover.pdf", b"%PDF cover")
    store.insert_document(job_id=job_id, kind="cv_pdf", content_hash="h1", file_path=str(cv_pdf), qa_passed=True)
    store.insert_document(job_id=job_id, kind="cv_docx", content_hash="h2", file_path=str(cv_docx), qa_passed=True)
    store.insert_document(job_id=job_id, kind="cover_pdf", content_hash="h3", file_path=str(cover_pdf), qa_passed=True)
    tailoring_plan = {
        "screening_answers": {
            "why_this_role": "My SQL and Power BI projects map directly to your analytics team.",
        },
        "needs_user_questions": ["Confirm availability for a July start."],
    }
    app_id = seed_application(
        store,
        job_id,
        status="approved",
        adapter_name="human_pack",
        submission_tier="tier3_human_pack",
        tailoring_plan=tailoring_plan,
    )
    job = store.get_job(job_id)
    adapter = HumanPackAdapter(cfg, store, cfg.load_profile(), dry_run=True)
    result = adapter.run(job, store.get_application(app_id))
    assert result.status == "needs_user"
    assert result.apply_pack_path is not None
    pack_path = Path(result.apply_pack_path)
    assert pack_path.is_file()
    content = pack_path.read_text(encoding="utf-8")
    assert "https://bigcorp.myworkdayjobs.com/en-US/External/job/123" in content
    assert "Fit & Worth-It Summary" in content
    assert "84.0/100" in content and "78.5/100" in content
    assert str(cv_pdf) in content
    assert str(cv_docx) in content
    assert str(cover_pdf) in content
    assert "Australian Citizen / Permanent Resident" in content
    assert "why_this_role" in content or "Why This Role" in content
    assert "No formal full-time BI experience yet." in content
    assert "Confirm availability for a July start." in content
    assert "Tailored 90-Word Hiring-Manager Outreach Draft" in content
    assert "Hi Big Corp team" in content
    word_match = re.search(r"Word count: (\d+)", content)
    assert word_match is not None
    word_count = int(word_match.group(1))
    assert 60 <= word_count <= 120


# ----------------------------------------------------------------------
# 7. Worker tests
# ----------------------------------------------------------------------
def _seed_doc_files(cfg: RuntimeConfig, store: JobStore, job_id: int, tmp_path: Path) -> dict[str, Path]:
    cv_pdf = write_bytes(tmp_path / "worker_out" / "cv.pdf", b"%PDF cv")
    cv_docx = write_bytes(tmp_path / "worker_out" / "cv.docx", b"PK cv")
    cover_pdf = write_bytes(tmp_path / "worker_out" / "cover.pdf", b"%PDF cover")
    store.insert_document(job_id=job_id, kind="cv_pdf", content_hash="c1", file_path=str(cv_pdf), qa_passed=True)
    store.insert_document(job_id=job_id, kind="cv_docx", content_hash="c2", file_path=str(cv_docx), qa_passed=True)
    store.insert_document(job_id=job_id, kind="cover_pdf", content_hash="c3", file_path=str(cover_pdf), qa_passed=True)
    return {"cv_pdf": cv_pdf, "cv_docx": cv_docx, "cover_pdf": cover_pdf}


def test_worker_respects_kill_switch(cfg: RuntimeConfig, store: JobStore, tmp_path: Path):
    job_id = seed_job(store)
    app_id = seed_application(store, job_id)
    _seed_doc_files(cfg, store, job_id, tmp_path)
    store.set_paused(True, reason="kill")
    factory = FakeSMTPFactory()
    summary = run_submission_worker(cfg, store, dry_run=False, smtp_factory=factory)
    assert summary["paused"] is True
    assert summary["processed"] == 0
    assert summary["stopped_reason"] == "paused"
    assert factory.calls == 0
    assert store.get_application(app_id)["status"] == "approved"


def test_worker_dry_run_email_simulates_without_send(cfg: RuntimeConfig, store: JobStore, tmp_path: Path):
    job_id = seed_job(store)
    app_id = seed_application(store, job_id)
    _seed_doc_files(cfg, store, job_id, tmp_path)
    factory = FakeSMTPFactory()
    summary = run_submission_worker(cfg, store, smtp_factory=factory)
    assert summary["dry_run"] is True
    assert summary["processed"] == 1
    assert summary["prefilled"] == 1
    assert factory.calls == 0
    app = store.get_application(app_id)
    assert app["status"] == "prefilled"
    job = store.get_job(job_id)
    assert job["pipeline_state"] == "needs_user"
    rows = store.fetch_unsent_outbox()
    assert len(rows) == 1
    assert rows[0]["severity"] == "action_required"
    assert "Dry-run email prepared" in rows[0]["title"]
    messages = flush_outbox(cfg, store)
    assert len(messages) == 1
    assert messages[0].startswith("[JOBSEARCH ACTION REQUIRED]")
    assert f"Reply: resolved {app_id}" in messages[0]
    assert flush_outbox(cfg, store) == []


def test_worker_real_email_send_updates_state(cfg: RuntimeConfig, store: JobStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _email_env(monkeypatch)
    job_id = seed_job(store)
    app_id = seed_application(store, job_id)
    _seed_doc_files(cfg, store, job_id, tmp_path)
    factory = FakeSMTPFactory()
    summary = run_submission_worker(cfg, store, dry_run=False, smtp_factory=factory)
    assert summary["processed"] == 1
    assert summary["submitted"] == 1
    assert factory.calls == 1
    sent = factory.instances[0].sent_messages[0]
    parsed = email.message_from_bytes(sent.as_bytes(), policy=policy.default)
    names = [part.get_filename() for part in parsed.iter_attachments()]
    assert "cv.pdf" in names
    assert "cv.docx" in names
    assert "cover.pdf" in names
    app = store.get_application(app_id)
    assert app["status"] == "submitted"
    assert app["confirmation_id"]
    job = store.get_job(job_id)
    assert job["pipeline_state"] == "submitted"
    rows = store.fetch_unsent_outbox()
    assert any("Application sent" in r["title"] for r in rows)


def test_worker_tier2_lever_prefill_handoff(cfg: RuntimeConfig, store: JobStore, tmp_path: Path):
    job_id = seed_job(
        store,
        apply_url="https://jobs.lever.co/acme/123/apply",
        canonical_url="https://jobs.lever.co/acme/123/apply",
        ats_vendor="lever",
        submission_tier="tier2_ats_prefill",
    )
    app_id = seed_application(
        store, job_id, adapter_name="lever", submission_tier="tier2_ats_prefill"
    )
    _seed_doc_files(cfg, store, job_id, tmp_path)
    fields = [
        FakeElement(id="name", name="name", type="text", label="Full name"),
        FakeElement(id="email", name="email", type="email", label="Email"),
        FakeElement(id="resume", name="resume", type="file", label="Resume"),
        FakeElement(id="cb1", name="cb1", type="checkbox", label="I agree to terms"),
    ]
    page = FakePage(url="https://jobs.lever.co/acme/123/apply", html="<form></form>", fields=fields)
    summary = run_submission_worker(
        cfg, store, dry_run=False, page_factory=lambda url: page
    )
    assert summary["processed"] == 1
    assert summary["prefilled"] == 1
    app = store.get_application(app_id)
    assert app["status"] == "prefilled"
    assert app["pre_submit_screenshot_path"]
    assert Path(app["pre_submit_screenshot_path"]).is_file()
    job = store.get_job(job_id)
    assert job["pipeline_state"] == "needs_user"
    assert page.checkbox_clicks == []
    rows = store.fetch_unsent_outbox()
    assert len(rows) == 1
    assert "Prefilled" in rows[0]["title"]
    messages = flush_outbox(cfg, store)
    assert messages[0].startswith("[JOBSEARCH ACTION REQUIRED]")
    assert "Lever rule" in messages[0]


def test_worker_tier3_human_pack_and_outbox(cfg: RuntimeConfig, store: JobStore, tmp_path: Path):
    job_id = seed_job(
        store,
        company="Big Corp",
        title="Junior Data Analyst",
        apply_url="https://bigcorp.myworkdayjobs.com/en-US/External/job/123",
        canonical_url="https://bigcorp.test/jobs/123",
        ats_vendor="workday",
        submission_tier="tier3_human_pack",
    )
    # Empty adapter_name should route via select_adapter -> human_pack.
    app_id = seed_application(
        store, job_id, adapter_name="", submission_tier="tier3_human_pack"
    )
    _seed_doc_files(cfg, store, job_id, tmp_path)
    summary = run_submission_worker(cfg, store)
    assert summary["processed"] == 1
    assert summary["needs_user"] == 1
    app = store.get_application(app_id)
    assert app["status"] == "needs_user"
    result_json = json.loads(app["result_json"])
    assert result_json["apply_pack_path"]
    pack_path = Path(result_json["apply_pack_path"])
    assert pack_path.is_file()
    job = store.get_job(job_id)
    assert job["pipeline_state"] == "needs_user"
    rows = store.fetch_unsent_outbox()
    assert len(rows) == 1
    assert rows[0]["severity"] == "action_required"
    messages = flush_outbox(cfg, store)
    assert messages[0].startswith("[JOBSEARCH APPLY PACK]")
    assert str(pack_path) in messages[0]
    assert f"Reply: resolved {app_id}" in messages[0]


def test_worker_auto_apply_safe_tier_eligibility(tmp_path: Path):
    auto_cfg = make_cfg(
        tmp_path,
        label="auto",
        pipeline_overrides={
            "autonomy": {
                "mode": "auto_apply_safe_tier",
                "enable_auto_apply_safe_tier": True,
                "safe_tier_allowlist": ["direct_email"],
                "dry_run": True,
            }
        },
    )
    auto_store = JobStore(auto_cfg.db_path)
    job_id = seed_job(auto_store)
    app_id = seed_application(auto_store, job_id, status="awaiting_approval", adapter_name="direct_email")
    _seed_doc_files(auto_cfg, auto_store, job_id, tmp_path)
    summary = run_submission_worker(auto_cfg, auto_store, smtp_factory=FakeSMTPFactory())
    assert summary["processed"] == 1
    app = auto_store.get_application(app_id)
    assert app["status"] == "prefilled"
    assert app["approved_by"] == "auto_apply_safe_tier"
    assert app["approved_at"] is not None

    # Same awaiting application is NOT processed unless mode + safety switch allow it.
    default_cfg = make_cfg(tmp_path, label="no-auto")
    default_store = JobStore(default_cfg.db_path)
    job_id2 = seed_job(default_store)
    app_id2 = seed_application(default_store, job_id2, status="awaiting_approval", adapter_name="direct_email")
    _seed_doc_files(default_cfg, default_store, job_id2, tmp_path)
    summary2 = run_submission_worker(default_cfg, default_store, smtp_factory=FakeSMTPFactory())
    assert summary2["processed"] == 0
    assert default_store.get_application(app_id2)["status"] == "awaiting_approval"

    # Safe-tier allowlist excludes non-safe adapter.
    auto_store2 = JobStore(make_cfg(
        tmp_path,
        label="auto2",
        pipeline_overrides={
            "autonomy": {
                "mode": "auto_apply_safe_tier",
                "enable_auto_apply_safe_tier": True,
                "safe_tier_allowlist": ["direct_email"],
                "dry_run": True,
            }
        },
    ).db_path)
    auto_cfg2 = load_runtime_config(home=tmp_path / "auto2" / "home", config_dir=tmp_path / "auto2" / "config")
    job_id3 = seed_job(
        auto_store2,
        apply_url="https://jobs.lever.co/acme/123/apply",
        canonical_url="https://jobs.lever.co/acme/123/apply",
        ats_vendor="lever",
        submission_tier="tier2_ats_prefill",
    )
    app_id3 = seed_application(
        auto_store2, job_id3, status="awaiting_approval", adapter_name="lever", submission_tier="tier2_ats_prefill"
    )
    summary3 = run_submission_worker(auto_cfg2, auto_store2, dry_run=False)
    assert summary3["processed"] == 0
    assert auto_store2.get_application(app_id3)["status"] == "awaiting_approval"


def test_worker_daily_cap_and_company_cooldown(tmp_path: Path):
    # Daily cap enforcement.
    cap_cfg = make_cfg(tmp_path, label="capworker", pipeline_overrides={"autonomy": {"daily_submission_cap": 1}})
    cap_store = JobStore(cap_cfg.db_path)
    prior_job = seed_job(cap_store, company="Other Co", apply_url="mailto:jobs@other.test")
    prior_app = seed_application(cap_store, prior_job)
    cap_store.update_application(prior_app, status="submitted", submitted_at=utcnow_iso())
    job_id = seed_job(cap_store)
    app_id = seed_application(cap_store, job_id)
    _seed_doc_files(cap_cfg, cap_store, job_id, tmp_path)
    factory = FakeSMTPFactory()
    summary = run_submission_worker(cap_cfg, cap_store, dry_run=False, smtp_factory=factory)
    assert summary["processed"] == 0
    assert summary["stopped_reason"] == "daily_cap"
    assert factory.calls == 0
    assert cap_store.get_application(app_id)["status"] == "approved"

    # Company cooldown enforcement at worker level.
    cool_cfg = make_cfg(tmp_path, label="coolworker")
    cool_store = JobStore(cool_cfg.db_path)
    old_job = seed_job(cool_store, company="Acme Corp", title="Old Role")
    old_app = seed_application(cool_store, old_job)
    cool_store.update_application(old_app, status="submitted", submitted_at=utcnow_iso())
    new_job = seed_job(cool_store, company="Acme Corp", title="New Role")
    new_app = seed_application(cool_store, new_job)
    _seed_doc_files(cool_cfg, cool_store, new_job, tmp_path)
    factory2 = FakeSMTPFactory()
    summary2 = run_submission_worker(cool_cfg, cool_store, dry_run=False, smtp_factory=factory2)
    assert summary2["processed"] == 1
    assert summary2["skipped"] == 1
    assert factory2.calls == 0
    assert cool_store.get_application(new_app)["status"] == "skipped"
    assert cool_store.get_job(new_job)["pipeline_state"] == "skipped"


# ----------------------------------------------------------------------
# 8. Outbox formatting & flush tests
# ----------------------------------------------------------------------
def test_format_outbox_message_markers_and_reply_lines():
    approval = format_outbox_message(
        {
            "id": 1,
            "severity": "approval",
            "title": "Review application — Acme — Data Analyst",
            "body": "Fit score 82/100. Worth it 75/100.",
            "job_id": 10,
            "application_id": 42,
            "attachments_json": "[]",
        }
    )
    assert approval.startswith("[JOBSEARCH APPROVAL]\n")
    assert "Review application — Acme — Data Analyst" in approval
    assert "App ID: 42" in approval and "Job ID: 10" in approval
    assert "Reply: approve 10 | skip 10" in approval
    assert "Reply: approve 42" not in approval

    action = format_outbox_message(
        {
            "id": 2,
            "severity": "action_required",
            "title": "Action required — Acme — Data Analyst",
            "body": "reCAPTCHA detected; human action required.",
            "job_id": 10,
            "application_id": 43,
            "attachments_json": json.dumps(["/tmp/evidence.png"]),
        }
    )
    assert action.startswith("[JOBSEARCH ACTION REQUIRED]\n")
    assert "reCAPTCHA detected" in action
    assert "Attachments:\n- /tmp/evidence.png" in action
    assert "Reply: resolved 10" in action
    assert "Reply: resolved 43" not in action

    pack = format_outbox_message(
        {
            "id": 3,
            "severity": "action_required",
            "title": "Apply pack ready — Acme — Data Analyst",
            "body": "Apply pack: /tmp/apply_pack.md",
            "job_id": 10,
            "application_id": 44,
            "attachments_json": json.dumps(["/tmp/apply_pack.md"]),
        }
    )
    assert pack.startswith("[JOBSEARCH APPLY PACK]\n")
    assert "/tmp/apply_pack.md" in pack
    assert "Reply: resolved 10" in pack
    assert "Reply: resolved 44" not in pack

    explicit = format_outbox_message(
        {
            "id": 4,
            "severity": "action_required",
            "title": "[JOBSEARCH APPLY PACK] Apply pack ready",
            "body": "Manual submission required.",
            "application_id": 45,
        }
    )
    assert explicit.startswith("[JOBSEARCH APPLY PACK]\n")
    assert explicit.count("[JOBSEARCH APPLY PACK]") == 1


def test_flush_outbox_dedup_and_mark_sent(cfg: RuntimeConfig, store: JobStore):
    job_id = seed_job(store)
    app_id = seed_application(store, job_id, status="awaiting_approval")

    first = store.enqueue_outbox(
        dedupe_key="approval:1",
        channel="telegram",
        severity="approval",
        title="Review application — Acme — Data Analyst",
        body="Approve or skip.",
        job_id=job_id,
        application_id=app_id,
    )
    assert first is not None
    duplicate = store.enqueue_outbox(
        dedupe_key="approval:1",
        channel="telegram",
        severity="approval",
        title="Review application — Acme — Data Analyst",
        body="Approve or skip.",
        job_id=job_id,
        application_id=app_id,
    )
    assert duplicate is None
    store.enqueue_outbox(
        dedupe_key="action:2",
        channel="telegram",
        severity="action_required",
        title="Action required — Acme — Data Analyst",
        body="CAPTCHA detected.",
        job_id=job_id,
        application_id=app_id,
    )

    preview = flush_outbox(cfg, store, mark_sent=False)
    assert len(preview) == 2
    assert preview[0].startswith("[JOBSEARCH APPROVAL]")
    assert preview[1].startswith("[JOBSEARCH ACTION REQUIRED]")
    assert len(store.fetch_unsent_outbox()) == 2  # still unsent

    sent = flush_outbox(cfg, store, mark_sent=True)
    assert len(sent) == 2
    assert store.fetch_unsent_outbox() == []
    assert flush_outbox(cfg, store) == []


# ----------------------------------------------------------------------
# 9. Regression tests: SSRF/domain guard, worker routing, outbox job IDs
# ----------------------------------------------------------------------
def test_host_expected_domains_does_not_mangle_workday(cfg: RuntimeConfig, store: JobStore):
    from jobsearch.submit.adapters.base import AdapterResult, SubmissionAdapter

    class _WorkdayAdapter(SubmissionAdapter):
        adapter_name = "workday_test"
        expected_domains = ["workday.com"]

        def run(self, job: dict[str, Any], application: dict[str, Any] | None = None, *, answers: Any = None, documents: Any = None) -> AdapterResult:
            return AdapterResult(status="needs_user")

    adapter = _WorkdayAdapter(cfg, store, cfg.load_profile())
    assert adapter._host_is_expected("https://workday.com/apply")
    assert adapter._host_is_expected("https://www.workday.com/apply")
    assert not adapter._host_is_expected("https://evil-workday.com/apply")
    # Job-supplied hosts must never be appended to the static allowlist.
    assert adapter._expected_domains_for_job(
        {
            "apply_url": "https://attacker.example/apply",
            "canonical_url": "https://attacker.example/job",
        }
    ) == ["workday.com"]


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "http://127.0.0.1/apply",
        "https://127.0.0.1/apply",
        "https://localhost/apply",
        "https://evil.example/apply",
    ],
)
def test_ats_prefill_blocks_unsafe_urls_before_page_goto(
    cfg: RuntimeConfig, store: JobStore, bad_url: str
):
    job_id = seed_job(
        store,
        apply_url=bad_url,
        canonical_url=bad_url,
        ats_vendor="greenhouse",
        submission_tier="tier2_ats_prefill",
    )
    job = store.get_job(job_id)
    app_id = seed_application(
        store, job_id, adapter_name="greenhouse", submission_tier="tier2_ats_prefill"
    )
    page = FakePage(url=bad_url, html="<form></form>", text="Apply")
    factory_calls: list[str] = []

    def factory(url: str) -> FakePage:
        factory_calls.append(url)
        return page

    adapter = GreenhouseAdapter(
        cfg, store, cfg.load_profile(), dry_run=False, page_factory=factory
    )
    result = adapter.run(job, store.get_application(app_id))
    assert result.status == "needs_user"
    assert any(b.get("type") == "unsafe_url" for b in result.blockers)
    assert result.pre_submit_screenshot is None
    assert page.visited_urls == []
    assert factory_calls == []


def test_outbox_reply_commands_use_job_id_not_application_id():
    approval = format_outbox_message(
        {
            "id": 11,
            "severity": "approval",
            "title": "Review application — Acme — Data Analyst",
            "body": "Approve or skip.",
            "job_id": 77,
            "application_id": 5,
            "attachments_json": "[]",
        }
    )
    assert "App ID: 5" in approval and "Job ID: 77" in approval
    assert "Reply: approve 77 | skip 77" in approval
    assert "Reply: approve 5" not in approval

    action = format_outbox_message(
        {
            "id": 12,
            "severity": "action_required",
            "title": "Action required — Acme — Data Analyst",
            "body": "Human review needed.",
            "job_id": 88,
            "application_id": 6,
            "attachments_json": "[]",
        }
    )
    assert "Reply: resolved 88" in action
    assert "Reply: resolved 6" not in action


def test_worker_upgrades_human_pack_to_direct_email_for_mailto(
    cfg: RuntimeConfig, store: JobStore, tmp_path: Path
):
    job_id = seed_job(
        store,
        apply_url="mailto:jobs@acme.test",
        submission_tier="tier3_human_pack",
    )
    app_id = seed_application(
        store,
        job_id,
        adapter_name="human_pack",
        submission_tier="tier3_human_pack",
    )
    _seed_doc_files(cfg, store, job_id, tmp_path)
    summary = run_submission_worker(cfg, store, smtp_factory=FakeSMTPFactory())
    assert summary["processed"] == 1
    assert summary["results"][0]["adapter"] == "direct_email"
    assert summary["results"][0].get("dry_run_previewed") is True
    app = store.get_application(app_id)
    assert app["adapter_name"] == "direct_email"
    assert app["status"] == "prefilled"
    result_json = json.loads(app["result_json"])
    assert result_json["dry_run_previewed"] is True
    assert result_json["adapter"] == "direct_email"


def test_submit_adapter_resolves_chromium_pointer_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Hermes bakes /etc/hermes/chromium-executable-path as a one-line text
    # pointer. It must be resolved to the real binary before Playwright launch.
    real_bin = tmp_path / "real-chromium"
    real_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    real_bin.chmod(0o755)
    pointer = tmp_path / "chromium-executable-path"
    pointer.write_text(f"{real_bin}\n", encoding="utf-8")

    pointer_cfg = make_cfg(
        tmp_path,
        label="chromium-pointer",
        pipeline_overrides={
            "browser": {
                "chromium_executable": str(pointer),
                "headless": True,
            }
        },
    )
    assert resolve_chromium_executable(pointer_cfg) == str(real_bin)

    launch_kwargs: dict[str, Any] = {}

    class FakePage:
        url = "https://boards.greenhouse.io/acme/jobs/1"

    class FakeContext:
        def new_page(self) -> FakePage:
            return FakePage()

        def close(self) -> None:
            pass

    class FakeBrowser:
        def new_context(self, **kwargs: Any) -> FakeContext:
            return FakeContext()

        def close(self) -> None:
            pass

    class FakeChromium:
        def launch(self, **kwargs: Any) -> FakeBrowser:
            launch_kwargs.update(kwargs)
            return FakeBrowser()

    class FakePlaywright:
        chromium = FakeChromium()

    class FakeSyncPlaywright:
        def __enter__(self) -> FakePlaywright:
            return FakePlaywright()

        def __exit__(self, *args: Any) -> bool:
            return False

    sync_mod = types.ModuleType("playwright.sync_api")
    sync_mod.sync_playwright = lambda: FakeSyncPlaywright()  # type: ignore[attr-defined]
    pkg_mod = types.ModuleType("playwright")
    pkg_mod.sync_api = sync_mod  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright", pkg_mod)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", sync_mod)

    class _DummyAdapter(SubmissionAdapter):
        adapter_name = "dummy"
        expected_domains = ["boards.greenhouse.io"]

        def run(self, job, application=None, *, answers=None, documents=None) -> AdapterResult:
            return AdapterResult(status="prefilled")

    store = JobStore(pointer_cfg.db_path)
    adapter = _DummyAdapter(
        pointer_cfg, store, pointer_cfg.load_profile(), dry_run=False
    )
    with adapter._open_page("https://boards.greenhouse.io/acme/jobs/1") as page:
        assert isinstance(page, FakePage)
    assert launch_kwargs["executable_path"] == str(real_bin)
    assert launch_kwargs["executable_path"] != str(pointer)

    # A dangling pointer file must never be handed to Playwright as-is.
    bad_pointer = tmp_path / "bad-chromium-executable-path"
    bad_pointer.write_text("/definitely/missing/chromium\n", encoding="utf-8")
    bad_cfg = make_cfg(
        tmp_path,
        label="chromium-bad-pointer",
        pipeline_overrides={
            "browser": {
                "chromium_executable": str(bad_pointer),
                "headless": True,
            }
        },
    )
    from jobsearch.tailor import renderer_chromium

    monkeypatch.setattr(renderer_chromium.shutil, "which", lambda name: None)
    assert resolve_chromium_executable(bad_cfg) is None

    launch_kwargs.clear()
    bad_adapter = _DummyAdapter(
        bad_cfg, JobStore(bad_cfg.db_path), bad_cfg.load_profile(), dry_run=False
    )
    with bad_adapter._open_page("https://boards.greenhouse.io/acme/jobs/1"):
        pass
    assert "executable_path" not in launch_kwargs


def test_worker_refuses_scam_blocked_job_before_email(
    cfg: RuntimeConfig, store: JobStore, tmp_path: Path
):
    job_id = seed_job(store)
    store.update_job_fields(
        job_id,
        pipeline_state="approved",
        legitimacy_tier="scam_blocked",
    )
    app_id = seed_application(store, job_id, adapter_name="direct_email")
    _seed_doc_files(cfg, store, job_id, tmp_path)
    factory = FakeSMTPFactory()
    summary = run_submission_worker(cfg, store, dry_run=False, smtp_factory=factory)
    assert summary["processed"] == 1
    assert summary["skipped"] == 1
    assert factory.calls == 0
    result = summary["results"][0]
    assert result["status"] == "skipped"
    assert result["reason"] == "scam_blocked"
    app = store.get_application(app_id)
    assert app["status"] == "skipped"
    assert store.get_job(job_id)["pipeline_state"] == "skipped"
    assert store.fetch_unsent_outbox() == []


# ----------------------------------------------------------------------
# 10. SSRF CGNAT/domain ordering, Playwright flags/timeout/route guard,
#     and safe Chromium pointer resolution
# ----------------------------------------------------------------------
def test_ssrf_blocks_cgnat_and_checks_domains_before_dns(
    cfg: RuntimeConfig, store: JobStore, monkeypatch: pytest.MonkeyPatch
):
    import ipaddress

    import jobsearch.submit.adapters.base as base_mod

    adapter = GreenhouseAdapter(cfg, store, cfg.load_profile())
    assert base_mod._is_blocked_ip(ipaddress.ip_address("100.64.0.1"))
    assert base_mod._is_blocked_ip(ipaddress.ip_address("100.127.255.254"))
    assert not base_mod._is_blocked_ip(ipaddress.ip_address("8.8.8.8"))

    monkeypatch.setattr(base_mod, "_resolve_host_ips", lambda host: ("100.64.0.1",))
    err = adapter._validate_target_url("https://boards.greenhouse.io/acme/jobs/1")
    assert err and "blocked" in err.lower()
    assert "100.64.0.1" in err

    adapter.expected_domains = ["boards.greenhouse.io", "100.64.0.1"]
    literal_err = adapter._validate_target_url("https://100.64.0.1/apply")
    assert literal_err and "blocked" in literal_err.lower()

    def _fail_dns(host: str) -> tuple[str, ...]:
        raise AssertionError("DNS resolution must not run for a disallowed host")

    monkeypatch.setattr(base_mod, "_resolve_host_ips", _fail_dns)
    domain_err = adapter._validate_target_url("https://evil.example/apply")
    assert domain_err and "not in adapter allowed domains" in domain_err


def test_prefill_passes_navigation_timeout_and_docker_launch_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import jobsearch.submit.adapters.base as base_mod

    timeout_cfg = make_cfg(
        tmp_path,
        label="nav-timeout",
        pipeline_overrides={
            "browser": {
                "headless": True,
                "navigation_timeout_ms": 4321,
            }
        },
    )
    timeout_store = JobStore(timeout_cfg.db_path)
    job_id = seed_job(
        timeout_store,
        apply_url="https://boards.greenhouse.io/acme/jobs/1",
        canonical_url="https://boards.greenhouse.io/acme/jobs/1",
        ats_vendor="greenhouse",
        submission_tier="tier2_ats_prefill",
    )
    app_id = seed_application(
        timeout_store,
        job_id,
        adapter_name="greenhouse",
        submission_tier="tier2_ats_prefill",
    )
    page = FakePage(
        url="https://boards.greenhouse.io/acme/jobs/1",
        html="<form></form>",
        text="Apply",
        fields=[],
    )
    adapter = GreenhouseAdapter(
        timeout_cfg,
        timeout_store,
        timeout_cfg.load_profile(),
        dry_run=False,
        page_factory=lambda url: page,
    )
    result = adapter.run(
        timeout_store.get_job(job_id),
        timeout_store.get_application(app_id),
    )
    assert result.status == "prefilled", result.notes
    assert page.goto_kwargs["wait_until"] == "domcontentloaded"
    assert page.goto_kwargs["timeout"] == 4321

    # Playwright launch uses container-safe flags when root/in Docker.
    launch_kwargs: dict[str, Any] = {}

    class FakeContext:
        def new_page(self) -> Any:
            class _Page:
                url = "https://boards.greenhouse.io/acme/jobs/1"

            return _Page()

        def close(self) -> None:
            pass

    class FakeBrowser:
        def new_context(self, **kwargs: Any) -> FakeContext:
            return FakeContext()

        def close(self) -> None:
            pass

    class FakeChromium:
        def launch(self, **kwargs: Any) -> FakeBrowser:
            launch_kwargs.update(kwargs)
            return FakeBrowser()

    class FakePlaywright:
        chromium = FakeChromium()

    class FakeSyncPlaywright:
        def __enter__(self) -> FakePlaywright:
            return FakePlaywright()

        def __exit__(self, *args: Any) -> bool:
            return False

    sync_mod = types.ModuleType("playwright.sync_api")
    sync_mod.sync_playwright = lambda: FakeSyncPlaywright()  # type: ignore[attr-defined]
    pkg_mod = types.ModuleType("playwright")
    pkg_mod.sync_api = sync_mod  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright", pkg_mod)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", sync_mod)

    monkeypatch.setattr(base_mod, "_needs_no_sandbox", lambda: False)
    launch_adapter = GreenhouseAdapter(
        timeout_cfg, timeout_store, timeout_cfg.load_profile(), dry_run=False
    )
    with launch_adapter._open_page("https://boards.greenhouse.io/acme/jobs/1"):
        pass
    assert "--disable-dev-shm-usage" in launch_kwargs["args"]
    assert "--no-sandbox" not in launch_kwargs["args"]

    launch_kwargs.clear()
    monkeypatch.setattr(base_mod, "_needs_no_sandbox", lambda: True)
    with launch_adapter._open_page("https://boards.greenhouse.io/acme/jobs/1"):
        pass
    assert "--no-sandbox" in launch_kwargs["args"]
    assert "--disable-dev-shm-usage" in launch_kwargs["args"]


def test_page_route_guard_aborts_unsafe_redirects_and_subresources(
    cfg: RuntimeConfig, store: JobStore, monkeypatch: pytest.MonkeyPatch
):
    import jobsearch.submit.adapters.base as base_mod

    class _FakeRequest:
        def __init__(self, url: str) -> None:
            self.url = url

    class _FakeRoute:
        def __init__(self, url: str) -> None:
            self.request = _FakeRequest(url)
            self.aborted = 0
            self.continued = 0

        def abort(self) -> None:
            self.aborted += 1

        def continue_(self) -> None:
            self.continued += 1

    class _RoutePage:
        def __init__(self) -> None:
            self.handlers: list[tuple[str, Any]] = []

        def route(self, pattern: str, handler: Any) -> None:
            self.handlers.append((pattern, handler))

    page = _RoutePage()
    adapter = GreenhouseAdapter(
        cfg, store, cfg.load_profile(), dry_run=False, page_factory=lambda url: page
    )
    with adapter._open_page("https://boards.greenhouse.io/acme/jobs/1") as opened:
        assert opened is page
    assert len(page.handlers) == 1
    pattern, handler = page.handlers[0]
    assert pattern == "**/*"
    monkeypatch.setattr(base_mod, "_resolve_host_ips", lambda host: ("93.184.216.34",))

    for bad_url in (
        "http://boards.greenhouse.io/redirect",
        "https://127.0.0.1/secret",
        "https://localhost/secret",
        "https://169.254.169.254/latest/meta-data",
        "https://100.64.0.1/internal",
        "https://[::1]/secret",
        "https://10.0.0.5/internal",
        "https://192.168.1.5/internal",
        "https://metadata.google.internal/computeMetadata/v1/",
    ):
        route = _FakeRoute(bad_url)
        handler(route)
        assert route.aborted == 1, bad_url
        assert route.continued == 0, bad_url

    for good_url in (
        "https://boards.greenhouse.io/acme/jobs/1",
        "https://cdn.greenhouse.io/assets/app.js",
    ):
        route = _FakeRoute(good_url)
        handler(route)
        assert route.continued == 1, good_url
        assert route.aborted == 0, good_url


def test_chromium_fallback_never_reads_whole_file_or_returns_broken_pointer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from jobsearch.tailor import renderer_chromium

    real_bin = tmp_path / "real-chromium"
    real_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    real_bin.chmod(0o755)
    pointer = tmp_path / "chromium-pointer"
    pointer.write_text(f"{real_bin}\n", encoding="utf-8")
    cfg = make_cfg(
        tmp_path,
        label="chromium-safe-fallback",
        pipeline_overrides={
            "browser": {"chromium_executable": str(pointer), "headless": True}
        },
    )

    def _forbid_read_bytes(self: Path) -> bytes:
        raise AssertionError("resolve_chromium_executable must not call read_bytes()")

    monkeypatch.setattr(Path, "read_bytes", _forbid_read_bytes)
    monkeypatch.setattr(
        renderer_chromium,
        "find_chromium_executable",
        lambda c: (_ for _ in ()).throw(RuntimeError("resolution unavailable")),
    )
    assert resolve_chromium_executable(cfg) == str(real_bin)

    # Even if a delegated resolver returns a dangling executable text pointer,
    # base must reject it rather than handing it to Playwright.
    dangling = tmp_path / "dangling-chromium-pointer"
    dangling.write_text("/definitely/missing/chromium\n", encoding="utf-8")
    dangling.chmod(0o755)
    bad_cfg = make_cfg(
        tmp_path,
        label="chromium-dangling-delegated",
        pipeline_overrides={
            "browser": {"chromium_executable": str(dangling), "headless": True}
        },
    )
    monkeypatch.setattr(
        renderer_chromium, "find_chromium_executable", lambda c: str(dangling)
    )
    assert resolve_chromium_executable(bad_cfg) is None
