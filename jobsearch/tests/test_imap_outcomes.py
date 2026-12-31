"""Tests for deterministic inbound outcome/OA classification and IMAP v2 safety."""

from __future__ import annotations

import email
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

import httpx
import pytest
import respx

from jobsearch.config import load_runtime_config
from jobsearch.db.store import JobStore
from jobsearch.ingest import base
from jobsearch.ingest.imap_alerts import (
    DEFAULT_TRUSTED_SENDER_DOMAINS,
    ImapAlertsSource,
    evaluate_sender_auth,
    parse_alert_email,
)
from jobsearch.ingest.imap_outcomes import (
    _provider_from_links,
    classify_inbound_email,
    emit_due_assessment_reminders,
    extract_deadline,
    run_outcome_watch,
)


@pytest.fixture(autouse=True)
def _fast_dns(monkeypatch):
    monkeypatch.setattr(base, "_resolve_host_ips", lambda host: ("93.184.216.34",))


@pytest.fixture
def store(tmp_path):
    return JobStore(tmp_path / "state" / "jobsearch.db")


@pytest.fixture
def cfg(tmp_path):
    return load_runtime_config(home=tmp_path)


def make_email(
    *,
    sender: str,
    subject: str,
    body: str = "",
    to: str = "candidate@example.com",
    date: str | None = "Wed, 30 Dec 2026 10:00:00 +0000",
    html: bool = False,
    headers: dict[str, str] | None = None,
    message_id: str | None = None,
) -> bytes:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = to
    msg["Subject"] = subject
    if date:
        msg["Date"] = date
    if message_id:
        msg["Message-ID"] = message_id
    for k, v in (headers or {}).items():
        msg[k] = v
    if html:
        msg.set_content(body, subtype="html")
    else:
        msg.set_content(body)
    return msg.as_bytes()


def insert_job_app(
    store: JobStore,
    *,
    company: str,
    title: str,
    status: str = "submitted",
    app_id: int | None = None,
    confirmation_id: str | None = None,
    ats_slug: str | None = None,
) -> tuple[int, int]:
    job_id, _, _ = store.upsert_job_and_sighting(
        canonical_key=f"url:test-{company.lower().replace(' ', '-')}-{title.lower().replace(' ', '-')}-{app_id or ''}",
        canonical_url=f"https://example.com/jobs/{company}/{title}".replace(" ", "-"),
        apply_url=f"https://example.com/jobs/{company}/{title}".replace(" ", "-"),
        company=company,
        company_norm=company.lower(),
        title=title,
        title_norm=title.lower(),
        location="Sydney",
        remote_mode="unknown",
        employment_type=None,
        seniority=None,
        salary_min=None,
        salary_max=None,
        salary_currency=None,
        salary_period=None,
        posted_at=None,
        deadline_at=None,
        description_md="",
        description_hash="h",
        language="en",
        ats_vendor="greenhouse" if ats_slug else None,
        ats_slug=ats_slug,
        ats_job_id="1" if ats_slug else None,
        is_direct_employer=True,
        applicant_count=None,
        source_id="test",
        external_key=f"{company}-{title}-{app_id}",
        source_job_id=f"{company}-{title}-{app_id}",
        raw_url=f"https://example.com/jobs/{company}/{title}".replace(" ", "-"),
    )
    if app_id is not None:
        now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        with store.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO applications(
                    id, job_id, idempotency_key, autonomy_mode, submission_tier, adapter_name,
                    status, confirmation_id, outcome_status, created_at, updated_at
                ) VALUES (?, ?, ?, 'approval_required', 'tier2_ats_prefill', 'direct_email', ?, ?, NULL, ?, ?)
                """,
                (app_id, job_id, f"app:{app_id}:{company}", status, confirmation_id, now, now),
            )
        return app_id, job_id
    app_id2, _ = store.create_or_get_application(
        job_id=job_id,
        idempotency_key=f"app:{company}:{title}",
        autonomy_mode="approval_required",
        submission_tier="tier2_ats_prefill",
        adapter_name="direct_email",
        status=status,
    )
    if confirmation_id:
        store.update_application(app_id2, confirmation_id=confirmation_id)
    return app_id2, job_id


class FakeIMAP:
    def __init__(self, messages: list[bytes], *, uidvalidity: int = 12345):
        self.messages = messages
        self.uidvalidity = uidvalidity
        self.calls: list[tuple] = []
        self.store_calls: list[tuple] = []

    def select(self, folder, readonly=False):
        self.calls.append(("select", folder, readonly))
        return "OK", [b"1"]

    def response(self, code):
        self.calls.append(("response", code))
        if code.upper() == "UIDVALIDITY":
            return "UIDVALIDITY", [str(self.uidvalidity).encode()]
        return None, [None]

    def uid(self, command, *args):
        self.calls.append(("uid", command, *args))
        cmd = str(command).lower()
        if cmd == "search":
            criteria = args[-1] if args else "ALL"
            if isinstance(criteria, bytes):
                criteria = criteria.decode()
            if criteria == "ALL":
                uids = list(range(1, len(self.messages) + 1))
            elif ":" in criteria:
                start = int(str(criteria).split(":")[0])
                uids = [i for i in range(1, len(self.messages) + 1) if i >= start]
            else:
                uids = list(range(1, len(self.messages) + 1))
            return "OK", [(" ".join(str(u) for u in uids)).encode()]
        if cmd == "fetch":
            uid = int(args[0])
            if 1 <= uid <= len(self.messages):
                raw = self.messages[uid - 1]
                return "OK", [(f"1 (UID {uid} BODY[] {{{len(raw)}}}".encode(), raw), b")"]
            return "OK", [None]
        raise AssertionError(f"unexpected uid command {command}")

    def store(self, *args, **kwargs):
        self.store_calls.append((args, kwargs))
        raise AssertionError("IMAP STORE must never be called on shared mailbox")

    def logout(self):
        self.calls.append(("logout",))


def fetch_all_outbox(store: JobStore) -> list[dict]:
    with store.read_conn() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM outbox ORDER BY id").fetchall()]


# ---------------------------------------------------------------------------
# Acceptance classification tests (Section 2.8)
# ---------------------------------------------------------------------------


def test_01_hackerrank_glean_assessment_urgent():
    raw = make_email(
        sender="Glean <support@hackerrankforwork.com>",
        subject="Glean has invited you to take the Software Engineer Intern assessment",
        body=(
            "Glean has invited you to take the Software Engineer Intern assessment.\n"
            "Please complete it by October 22, 2026 at 11:59 PM PT.\n"
            "Start test: https://www.hackerrank.com/test/abc123?utm_source=email\n"
            "Unsubscribe: https://www.hackerrank.com/unsubscribe"
        ),
        headers={
            "Authentication-Results": "mx.google.com; dmarc=pass header.from=hackerrankforwork.com; spf=pass"
        },
    )
    res = classify_inbound_email(raw)
    assert res["classification"] == "assessment_urgent"
    assert res["company"] == "Glean"
    assert res["role"] == "Software Engineer Intern"
    assert res["deadline_at"] == "2026-10-23T06:59:00+00:00"
    assert res["deadline_tz"] == "PT"
    assert res["deadline_confidence"] == "high"
    assert any("hackerrank.com/test/abc123" in u for u in res["links"])
    assert "unsubscribe" not in (res["primary_link"] or "").lower()
    assert res["assessment_url"].startswith("https://www.hackerrank.com/test/")


def test_02_greenhouse_confirmation_with_actionable_oa_is_assessment():
    raw = make_email(
        sender="Acme Recruiting <no-reply@us.greenhouse-mail.io>",
        subject="Thank you for applying to Acme",
        body=(
            "Thank you for applying to Acme. We received your application for Data Analyst.\n"
            "Please complete the online assessment by November 30, 2026.\n"
            "Start: https://www.hackerrank.com/test/xyz987"
        ),
        html=True,
        headers={
            "Authentication-Results": "mx.google.com; dmarc=pass header.from=us.greenhouse-mail.io; dkim=pass header.d=greenhouse-mail.io"
        },
    )
    res = classify_inbound_email(raw)
    assert res["classification"] == "assessment_urgent"
    assert res["confirmation_signal"] is True
    assert res["deadline_at"] == "2026-11-30T12:59:59+00:00"
    assert res["provider"] == "HackerRank"


def test_03_greenhouse_conditional_hackerrank_mention_is_confirmation():
    raw = make_email(
        sender="Acme Recruiting <no-reply@us.greenhouse-mail.io>",
        subject="Thank you for applying to Acme",
        body=(
            "Thank you for applying to Acme. We received your application for Data Analyst.\n"
            "The first step for candidates who move forward is a HackerRank assessment.\n"
            "If your skills align, a recruiter will reach out to schedule an interview."
        ),
        html=True,
    )
    res = classify_inbound_email(raw)
    assert res["classification"] == "confirmation", res
    assert res["classification"] != "assessment_urgent"
    assert res["classification"] != "interview_invite"
    assert res["company"] == "Acme"


def test_04_codesignal_reminder_assessment_not_completed():
    raw = make_email(
        sender="CodeSignal <noreply@codesignal.com>",
        subject="Reminder: Acme is waiting for your General Coding Assessment result",
        body=(
            "This invitation expires in 7 days.\n"
            "The invite expires by November 30, 2026.\n"
            "Start: https://app.codesignal.com/test/invite123"
        ),
    )
    res = classify_inbound_email(raw)
    assert res["classification"] == "assessment_urgent"
    assert res["assessment_completed"] is False
    assert res["provider"] == "CodeSignal"
    assert res["deadline_at"] == "2026-11-30T12:59:59+00:00"
    assert res["is_reminder"] is True


def test_05_ramp_rejection_company_and_match(store, cfg):
    app_id, job_id = insert_job_app(
        store, company="Ramp", title="Software Engineer Intern", status="submitted"
    )
    raw = make_email(
        sender="Ramp Recruiting <no-reply@ashbyhq.com>",
        subject="Your application to Ramp",
        body=(
            "Unfortunately, after careful consideration, we have decided to move forward "
            "with other candidates for this role."
        ),
        headers={
            "Authentication-Results": "mx.google.com; dmarc=pass header.from=ashbyhq.com; dkim=pass header.d=ashbyhq.com"
        },
    )
    res = classify_inbound_email(raw)
    assert res["classification"] == "rejection"
    assert res["company"] == "Ramp"
    assert res["company"] != "Ashby"

    fake = FakeIMAP([raw])
    summary = run_outcome_watch(cfg, store, imap_client=fake)
    assert summary["ok"] is True
    assert summary["processed"] == 1
    result = summary["results"][0]
    assert result["classification"] == "rejection"
    assert result["matched_application_id"] == app_id
    assert result["match_status"] == "matched"
    app = store.get_application(app_id)
    assert app["status"] == "rejected"
    assert app["outcome_status"] == "rejected"


def test_06_pure_storage_confirmation():
    raw = make_email(
        sender="Pure Storage <purestorage@myworkday.com>",
        subject="Application Received - Software Engineer Intern (Summer 2027)",
        body="Thank you for applying. We received your application.",
    )
    res = classify_inbound_email(raw)
    assert res["classification"] == "confirmation"
    assert res["company"] == "Pure Storage"
    assert res["role"] == "Software Engineer Intern"


def test_07_workday_incomplete_application_not_confirmation():
    raw = make_email(
        sender="Pure Storage <purestorage@myworkday.com>",
        subject="Complete your application to Pure Storage",
        body="You started an application to Pure Storage, but it has not yet been submitted.",
    )
    res = classify_inbound_email(raw)
    assert res["classification"] == "other"
    assert res["subtype"] == "incomplete_application"
    assert res["incomplete_application"] is True
    assert res["classification"] != "confirmation"


def test_08_verify_account_is_other_not_confirmation():
    raw = make_email(
        sender="Pure Storage <purestorage@myworkday.com>",
        subject="Verify your account",
        body="Your verification code is 123456. Verify your account to continue.",
    )
    res = classify_inbound_email(raw)
    assert res["classification"] == "other"
    assert res["subtype"] in ("account", "security_code")
    assert res["classification"] != "confirmation"


def test_09_skydio_human_interview_invite_p0(store, cfg):
    raw = make_email(
        sender="Jordan Lee <jordan.lee@skydio.com>",
        subject="Skydio - Interview invitation for Autonomy Engineer Intern",
        body=(
            "Hi,\nWe would love to chat with you for a 45-minute phone screen. "
            "Please select a time here: https://calendly.com/skydio-recruiting/phone-screen\n"
            "Best,\nJordan"
        ),
        headers={
            "Authentication-Results": "mx.google.com; dmarc=pass header.from=skydio.com; dkim=pass header.d=skydio.com"
        },
    )
    res = classify_inbound_email(raw)
    assert res["classification"] == "interview_invite"
    assert res["company"] == "Skydio"
    assert res["role"] == "Autonomy Engineer Intern"
    assert res["scheduling_url"] == "https://calendly.com/skydio-recruiting/phone-screen"
    assert res["is_human"] is True

    fake = FakeIMAP([raw])
    summary = run_outcome_watch(cfg, store, imap_client=fake)
    result = summary["results"][0]
    assert result["classification"] == "interview_invite"
    rows = fetch_all_outbox(store)
    assert len(rows) == 1
    assert rows[0]["title"].startswith("[P0 INTERVIEW INVITE]")
    assert "Skydio" in rows[0]["title"]
    assert "calendly.com" in rows[0]["body"]
    assert "Not auto-replied" in rows[0]["body"]
    assert rows[0]["severity"] == "action_required"


def test_10_conditional_interview_sentence_never_interview_invite():
    raw = make_email(
        sender="Acme Recruiting <no-reply@us.greenhouse-mail.io>",
        subject="Thank you for applying to Acme",
        body=(
            "Thank you for applying to Acme. If selected, a recruiter will schedule an interview "
            "with you."
        ),
    )
    res = classify_inbound_email(raw)
    assert res["classification"] in ("confirmation", "other")
    assert res["classification"] != "interview_invite"

    raw2 = make_email(
        sender="Acme Recruiting <no-reply@us.greenhouse-mail.io>",
        subject="Application update",
        body="If selected, a recruiter will schedule an interview with you.",
    )
    res2 = classify_inbound_email(raw2)
    assert res2["classification"] in ("confirmation", "other")
    assert res2["classification"] != "interview_invite"


def test_11_outbound_message_id_loop_closes_outcome_unknown(store, cfg):
    app_id, job_id = insert_job_app(
        store,
        company="Pure Storage",
        title="Software Engineer Intern",
        status="outcome_unknown",
        confirmation_id="<outbound-123@jobsearch.local>",
    )
    raw = make_email(
        sender="Pure Storage <purestorage@myworkday.com>",
        subject="Application Received - Software Engineer Intern",
        body="Thank you for applying. We received your application.",
        headers={
            "In-Reply-To": "<outbound-123@jobsearch.local>",
            "References": "<outbound-123@jobsearch.local>",
            "Authentication-Results": "mx.google.com; dmarc=pass header.from=myworkday.com; dkim=pass header.d=myworkday.com",
        },
    )
    fake = FakeIMAP([raw])
    summary = run_outcome_watch(cfg, store, imap_client=fake)
    res = summary["results"][0]
    assert res["classification"] == "confirmation"
    assert res["matched_application_id"] == app_id
    app = store.get_application(app_id)
    assert app["status"] == "submitted"
    assert app["submitted_at"] is not None
    with store.read_conn() as conn:
        events = conn.execute(
            "SELECT * FROM events WHERE application_id=? AND event_type='application.confirmation_received'",
            (app_id,),
        ).fetchall()
    assert len(events) >= 1
    rows = fetch_all_outbox(store)
    assert len(rows) == 1
    assert "closed outcome_unknown loop" in rows[0]["body"]


def test_12_gmail_plus_alias_matches_application_123(store, cfg):
    app_id, job_id = insert_job_app(
        store,
        company="Acme",
        title="Data Analyst",
        status="outcome_unknown",
        app_id=123,
    )
    raw = make_email(
        sender="Acme Recruiting <no-reply@us.greenhouse-mail.io>",
        subject="Application Received - Data Analyst",
        body="Thank you for applying. We received your application.",
        to="candidate+j123@gmail.com",
        headers={
            "Delivered-To": "candidate+j123@gmail.com",
            "Authentication-Results": "mx.google.com; dmarc=pass header.from=us.greenhouse-mail.io; dkim=pass header.d=greenhouse-mail.io",
        },
    )
    fake = FakeIMAP([raw])
    summary = run_outcome_watch(cfg, store, imap_client=fake)
    res = summary["results"][0]
    assert res["classification"] == "confirmation"
    assert res["matched_application_id"] == 123
    app = store.get_application(app_id)
    assert app["status"] == "submitted"


def test_13_unmatched_arctic_shores_oa_still_p0(store, cfg):
    raw = make_email(
        sender="Arctic Shores <noreply@arcticshores.com>",
        subject="Invitation to complete your online assessment",
        body=(
            "You have been invited to complete an online assessment. "
            "Please complete it by Friday, 2 January 2027 at 5:00 PM AEDT. "
            "Start here: https://assessment.arcticshores.com/start/abc"
        ),
        headers={
            "Authentication-Results": "mx.google.com; dmarc=pass header.from=arcticshores.com; dkim=pass header.d=arcticshores.com"
        },
    )
    res = classify_inbound_email(raw)
    assert res["classification"] == "assessment_urgent"
    assert res["provider"] == "Arctic Shores"
    assert "arcticshores.com" not in (res["company"] or "").lower()

    fake = FakeIMAP([raw])
    summary = run_outcome_watch(cfg, store, imap_client=fake)
    assert summary["ok"] is True
    result = summary["results"][0]
    assert result["classification"] == "assessment_urgent"
    assert result["match_status"] == "unmatched"
    rows = fetch_all_outbox(store)
    assert len(rows) == 1
    assert rows[0]["title"].startswith("[P0 URGENT OA]")
    assert "unmatched" in rows[0]["body"].lower()
    assert "assessment.arcticshores.com" in rows[0]["body"]

    with store.read_conn() as conn:
        arows = conn.execute("SELECT * FROM application_assessments").fetchall()
    assert len(arows) == 1
    assert arows[0]["application_id"] is None
    assert arows[0]["status"] == "pending"


@pytest.mark.parametrize(
    "text,expected_date,expected_tz,date_only",
    [
        ("Please complete by October 22, 2026 at 11:59 PM PT", "2026-10-23T06:59:00+00:00", "PT", False),
        ("Deadline: November 30, 2026", "2026-11-30T12:59:59+00:00", "Australia/Sydney", True),
        ("by 02/01/2027", "2027-01-02T12:59:59+00:00", "Australia/Sydney", True),
    ],
)
def test_14_deadline_formats(text, expected_date, expected_tz, date_only):
    base_dt = datetime(2026, 10, 1, 0, 0, tzinfo=timezone.utc)
    res = extract_deadline(text, email_dt=base_dt, require_cue=True)
    assert res["deadline_at"] == expected_date
    assert res["deadline_tz"] == expected_tz
    assert res["deadline_date_only"] is date_only


def test_14b_deadline_relative_and_ignore_duration():
    base_dt = datetime(2026, 12, 31, 0, 0, tzinfo=timezone.utc)
    # expires in 7 days
    r = extract_deadline("This invitation expires in 7 days.", email_dt=base_dt, require_cue=True)
    assert r["deadline_at"] == "2027-01-07T00:00:00+00:00"
    # within 48 hours
    r = extract_deadline("Please complete within 48 hours.", email_dt=base_dt, require_cue=True)
    assert r["deadline_at"] == "2027-01-02T00:00:00+00:00"
    # by 5pm tomorrow (Sydney AEDT UTC+11)
    r = extract_deadline("Please submit by 5pm tomorrow.", email_dt=base_dt, require_cue=True)
    assert r["deadline_at"] == "2027-01-01T06:00:00+00:00"
    assert r["deadline_date_only"] is False
    # duration statement ignored
    r = extract_deadline("The test takes 90 minutes.", email_dt=base_dt, require_cue=True)
    assert r["deadline_at"] is None
    assert r["deadline_confidence"] == "none"


def test_15_reminders_24h_2h_and_completion_cancels(store, cfg):
    t0 = datetime(2026, 12, 31, 0, 0, tzinfo=timezone.utc)
    raw = make_email(
        sender="Glean <support@hackerrankforwork.com>",
        subject="Glean has invited you to take the Software Engineer Intern assessment",
        body=(
            "Glean has invited you to take the Software Engineer Intern assessment. "
            "Please complete it within 47 hours. "
            "Start test: https://www.hackerrank.com/test/abc123"
        ),
        date="Thu, 31 Dec 2026 00:00:00 +0000",
        headers={
            "Authentication-Results": "mx.google.com; dmarc=pass header.from=hackerrankforwork.com; dkim=pass header.d=hackerrankforwork.com"
        },
    )
    # Freeze module clock for watcher/reminder runs.
    import jobsearch.ingest.imap_outcomes as mod

    orig_utcnow = mod.utcnow
    mod.utcnow = lambda: t0
    try:
        fake = FakeIMAP([raw])
        summary = run_outcome_watch(cfg, store, imap_client=fake)
        assert summary["results"][0]["classification"] == "assessment_urgent"
        outbox = fetch_all_outbox(store)
        assert len(outbox) == 1
        assert outbox[0]["title"].startswith("[P0 URGENT OA]")
        assert "hackerrank.com/test/abc123" in outbox[0]["body"]
        with store.read_conn() as conn:
            arow = dict(conn.execute("SELECT * FROM application_assessments").fetchone())
        assert arow["deadline_at"] == "2027-01-01T23:00:00+00:00"
        # 24h reminder fires when now crosses deadline - 24h.
        r1 = emit_due_assessment_reminders(cfg, store, now=t0 + timedelta(hours=23, minutes=30))
        assert r1["enqueued"] == 1 and r1["24h"] == 1
        assert len(fetch_all_outbox(store)) == 2
        # 2h reminder fires when now crosses deadline - 2h.
        r2 = emit_due_assessment_reminders(cfg, store, now=t0 + timedelta(hours=45, minutes=30))
        assert r2["enqueued"] == 1 and r2["2h"] == 1
        assert len(fetch_all_outbox(store)) == 3
        # Repeat call does not duplicate.
        r3 = emit_due_assessment_reminders(cfg, store, now=t0 + timedelta(hours=45, minutes=40))
        assert r3["enqueued"] == 0
        assert len(fetch_all_outbox(store)) == 3

        # Completion email cancels future reminders.
        completion = make_email(
            sender="HackerRank <support@hackerrankforwork.com>",
            subject="Thank you for completing the Software Engineer Intern assessment",
            body="Thank you for completing the assessment. Your submission has been received.",
            date="Fri, 01 Jan 2027 20:00:00 +0000",
            headers={
                "Authentication-Results": "mx.google.com; dmarc=pass header.from=hackerrankforwork.com; dkim=pass header.d=hackerrankforwork.com"
            },
        )
        fake2 = FakeIMAP([completion])
        run_outcome_watch(cfg, store, imap_client=fake2)
        with store.read_conn() as conn:
            arow = dict(conn.execute("SELECT * FROM application_assessments").fetchone())
        assert arow["status"] == "completed"
        assert arow["completed_at"]
        before = len(fetch_all_outbox(store))
        r4 = emit_due_assessment_reminders(cfg, store, now=t0 + timedelta(hours=46, minutes=30))
        assert r4["enqueued"] == 0
        assert len(fetch_all_outbox(store)) == before
    finally:
        mod.utcnow = orig_utcnow


def test_16_spoofed_dmarc_fail_no_auto_mutate_and_auth_unverified(store, cfg):
    app_id, job_id = insert_job_app(
        store,
        company="Pure Storage",
        title="Software Engineer Intern",
        status="outcome_unknown",
        confirmation_id="<orig@jobsearch.local>",
    )
    spoof_confirm = make_email(
        sender="Pure Storage <purestorage@myworkday.com>",
        subject="Application Received - Software Engineer Intern",
        body="Thank you for applying. We received your application.",
        headers={
            "In-Reply-To": "<orig@jobsearch.local>",
            "Authentication-Results": "mx.google.com; dmarc=fail header.from=myworkday.com; spf=fail",
        },
    )
    res = classify_inbound_email(spoof_confirm)
    assert res["auth_unverified"] is True
    assert res["auth_result"] == "unverified"
    assert "auth_unverified" in res["flags"]

    fake = FakeIMAP([spoof_confirm])
    summary = run_outcome_watch(cfg, store, imap_client=fake)
    r = summary["results"][0]
    assert r["auth_unverified"] is True
    assert r["matched_application_id"] == app_id
    app = store.get_application(app_id)
    assert app["status"] == "outcome_unknown"
    with store.read_conn() as conn:
        row = dict(conn.execute("SELECT * FROM inbound_emails").fetchone())
    assert row["auth_result"] == "unverified"
    assert "auth_unverified" in row["extracted_json"]

    # Urgent spoofed OA must NOT create assessment rows or enqueue any P0 alert.
    spoof_oa = make_email(
        sender="Glean <support@hackerrankforwork.com>",
        subject="Glean has invited you to take the Software Engineer Intern assessment",
        body="Please complete by October 22, 2026 at 11:59 PM PT. Start: https://www.hackerrank.com/test/spoof",
        headers={"Authentication-Results": "mx.google.com; dmarc=fail header.from=hackerrankforwork.com"},
    )
    fake2 = FakeIMAP([spoof_oa])
    s2 = run_outcome_watch(cfg, store, imap_client=fake2)
    assert s2["results"][0]["classification"] == "assessment_urgent"
    assert s2["results"][0]["auth_unverified"] is True
    assert s2["results"][0]["auth_blocked"] is True
    oa_rows = [
        r
        for r in fetch_all_outbox(store)
        if r["title"].startswith("[P0 URGENT OA]")
        and str(r["dedupe_key"]).startswith("assessment_initial:")
    ]
    assert len(oa_rows) == 0
    with store.read_conn() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM application_assessments").fetchone()["n"] == 0


def test_17_student_aid_form_is_other_no_alert(store, cfg):
    raw = make_email(
        sender="University Financial Aid <aid@university.example>",
        subject="Complete Your Form",
        body="Please complete your student aid form by January 15, 2027.",
    )
    res = classify_inbound_email(raw)
    assert res["classification"] == "other"
    assert res["subtype"] in (None, "non_employment")

    fake = FakeIMAP([raw])
    summary = run_outcome_watch(cfg, store, imap_client=fake)
    assert summary["results"][0]["classification"] == "other"
    assert fetch_all_outbox(store) == []


# ---------------------------------------------------------------------------
# IMAP alerts v2 tests
# ---------------------------------------------------------------------------


def test_imap_alerts_uid_cursor_body_peek_no_seen(store):
    email1 = make_email(
        sender="SEEK <alerts@seek.com.au>",
        subject="New SEEK jobs",
        body='<a href="https://www.seek.com.au/job/12345678">Data Analyst</a> Quantium Sydney NSW',
        html=True,
        to="me@example.com",
    )
    email2 = make_email(
        sender="SEEK <alerts@seek.com.au>",
        subject="New SEEK jobs",
        body='<a href="https://www.seek.com.au/job/22345678">Reporting Analyst</a> Culture Amp Melbourne VIC',
        html=True,
        to="me@example.com",
    )
    email3 = make_email(
        sender="SEEK <alerts@seek.com.au>",
        subject="New SEEK jobs",
        body='<a href="https://www.seek.com.au/job/32345678">Insights Officer</a> Eucalyptus Remote',
        html=True,
        to="me@example.com",
    )
    fake = FakeIMAP([email1, email2])
    src = ImapAlertsSource("imap_alerts", {}, store=store, imap_client=fake)
    jobs1 = src.fetch()
    assert len(jobs1) == 2
    assert all(j.ats_vendor == "seek" for j in jobs1)
    # BODY.PEEK[] used and never RFC822 / STORE \Seen.
    fetch_calls = [c for c in fake.calls if c[0] == "uid" and c[1] == "fetch"]
    assert fetch_calls
    assert all("BODY.PEEK[]" in str(c[-1]) for c in fetch_calls)
    assert not any("RFC822" in str(c) for c in fetch_calls)
    assert fake.store_calls == []
    # Cursor persisted in KV state.
    cursor = store.get_kv("imap_alerts:cursor:INBOX")
    assert cursor["uidvalidity"] == 12345
    assert cursor["last_uid"] == 2

    fake.messages.append(email3)
    jobs2 = src.fetch()
    assert len(jobs2) == 1
    assert jobs2[0].ats_job_id == "32345678"
    assert store.get_kv("imap_alerts:cursor:INBOX")["last_uid"] == 3


def test_imap_alerts_uidvalidity_change_resets_cursor(store):
    email1 = make_email(
        sender="SEEK <alerts@seek.com.au>",
        subject="New SEEK jobs",
        body='<a href="https://www.seek.com.au/job/12345678">Data Analyst</a> Quantium Sydney NSW',
        html=True,
    )
    fake = FakeIMAP([email1], uidvalidity=111)
    src = ImapAlertsSource("imap_alerts", {}, store=store, imap_client=fake)
    assert len(src.fetch()) == 1
    assert store.get_kv("imap_alerts:cursor:INBOX")["last_uid"] == 1
    fake.uidvalidity = 222
    assert len(src.fetch()) == 1
    cursor = store.get_kv("imap_alerts:cursor:INBOX")
    assert cursor["uidvalidity"] == 222
    assert cursor["last_uid"] == 1


def test_imap_alerts_unwrap_provider_links_and_ignore_footer():
    trusted = list(DEFAULT_TRUSTED_SENDER_DOMAINS)
    # Google Alerts wrapper -> Greenhouse.
    google_html = """
    <html><body><table>
      <tr><td>
        <a href="https://www.google.com/url?q=https%3A%2F%2Fboards.greenhouse.io%2Facme%2Fjobs%2F12345&sa=U&ved=x">Data Analyst</a>
        <div>Acme</div><div>Sydney NSW</div>
      </td></tr>
      <tr><td><a href="https://www.google.com/url?q=https%3A%2F%2Fwww.google.com%2Falerts">Manage alerts</a></td></tr>
    </table></body></html>
    """
    jobs = parse_alert_email(
        make_email(
            sender="Google Alerts <googlealerts-noreply@google.com>",
            subject="Google Alert - data analyst",
            body=google_html,
            html=True,
        ),
        trusted_senders=trusted,
    )
    assert len(jobs) == 1
    job = jobs[0]
    assert job.ats_vendor == "greenhouse"
    assert job.ats_slug == "acme"
    assert job.ats_job_id == "12345"
    assert job.url == "https://boards.greenhouse.io/acme/jobs/12345"

    # LinkedIn /comm/jobs/view, Indeed jk/data-jk, Glassdoor JV_IC/jobListingId,
    # Prosple opportunityId, APSJobs Id, Hatch -job_<token>, SEEK direct.
    cases = [
        (
            "https://www.linkedin.com/comm/jobs/view/9876543210/?trackingId=x",
            "linkedin",
            "9876543210",
        ),
        ("https://au.indeed.com/rc/clk/dl?jk=0123456789abcdef&from=ja", "indeed", "0123456789abcdef"),
        ("https://www.glassdoor.com.au/Job/role-JV_IC1234567890123_KO14,15.htm", "glassdoor", "1234567890123"),
        (
            "https://www.glassdoor.com.au/partner/jobListing.htm?jobListingId=2223334445556",
            "glassdoor",
            "2223334445556",
        ),
        (
            "https://au.prosple.com/graduate-employers/acme/jobs-internships/data-analyst?opportunityId=698064",
            "prosple",
            "698064",
        ),
        ("https://www.apsjobs.gov.au/s/job-details?Id=a05OY00000SNk5FYAT", "apsjobs", "a05OY00000SNk5FYAT"),
        (
            "https://hatch.team/jobs/snowflake-engineer-job_3Dfwevh8dcH2Ybct6lqxmtVw144",
            "hatch",
            "3Dfwevh8dcH2Ybct6lqxmtVw144",
        ),
    ]
    for url, portal, jid in cases:
        jobs = parse_alert_email(
            make_email(
                sender="SEEK <alerts@seek.com.au>",
                subject="New jobs",
                body=f'<a href="{url}">Data Analyst</a> Acme Sydney NSW',
                html=True,
            ),
            trusted_senders=["seek.com.au", "linkedin.com", "indeed.com", "glassdoor.com", "prosple.com", "apsjobs.gov.au", "hatch.team"],
        )
        assert jobs, f"failed to parse {url}"
        assert len(jobs) == 1
        assert jobs[0].ats_vendor == portal
        assert jobs[0].ats_job_id == jid

    # Indeed data-jk attribute when href is opaque.
    html_data_jk = """
    <div><a href="https://cts.indeed.com/v3/abc" data-jk="abcdef0123456789">Insights Officer</a>
    <span>Acme</span><span>Remote</span></div>
    """
    jobs = parse_alert_email(
        make_email(
            sender="Indeed <alert@indeed.com>",
            subject="New jobs",
            body=html_data_jk,
            html=True,
        ),
        trusted_senders=["indeed.com"],
    )
    assert len(jobs) == 1
    assert jobs[0].ats_vendor == "indeed"
    assert jobs[0].ats_job_id == "abcdef0123456789"

    # SEEK direct + footer/unsubscribe ignored.
    seek_html = """
    <table>
      <tr><td><a href="https://www.seek.com.au/job/55479726?type=standard">Data Analyst</a><br>Quantium<br>Sydney NSW</td></tr>
      <tr><td><a href="https://www.seek.com.au/job-alerts">Manage alerts</a></td></tr>
      <tr><td><a href="https://www.seek.com.au/unsubscribe?token=x">Unsubscribe</a></td></tr>
    </table>
    """
    jobs = parse_alert_email(
        make_email(sender="SEEK <alerts@seek.com.au>", subject="New SEEK jobs", body=seek_html, html=True),
        trusted_senders=["seek.com.au"],
    )
    assert len(jobs) == 1
    assert jobs[0].url == "https://www.seek.com.au/job/55479726"
    # Sender allowlist rejects untrusted domains.
    assert (
        parse_alert_email(
            make_email(sender="Evil <x@evil.example>", subject="Jobs", body=seek_html, html=True),
            trusted_senders=["seek.com.au"],
        )
        == []
    )


def test_imap_alerts_seek_click_redirect_unwrap_and_ssrf_guard():
    html = """
    <table>
      <tr><td><a href="https://click.email.seek.com.au/?qs=opaque-token">Data Analyst</a>
      <br>Quantium<br>Sydney NSW</td></tr>
    </table>
    """
    raw = make_email(
        sender="SEEK <alerts@seek.com.au>",
        subject="New SEEK jobs",
        body=html,
        html=True,
    )
    with respx.mock(assert_all_called=False) as mock:
        mock.head("https://click.email.seek.com.au/?qs=opaque-token").mock(
            return_value=httpx.Response(302, headers={"Location": "https://www.seek.com.au/job/55479726"})
        )
        jobs = parse_alert_email(raw, trusted_senders=["seek.com.au"])
    assert len(jobs) == 1
    assert jobs[0].ats_vendor == "seek"
    assert jobs[0].ats_job_id == "55479726"
    assert jobs[0].url == "https://www.seek.com.au/job/55479726"

    # SSRF guard: redirect to metadata IP must never be followed.
    with respx.mock(assert_all_called=False) as mock:
        mock.head("https://click.email.seek.com.au/?qs=bad-token").mock(
            return_value=httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data"})
        )
        metadata_route = mock.get("http://169.254.169.254/latest/meta-data").mock(
            return_value=httpx.Response(200, text="secret")
        )
        bad_html = """
        <a href="https://click.email.seek.com.au/?qs=bad-token">Data Analyst</a> Quantium Sydney NSW
        """
        jobs_bad = parse_alert_email(
            make_email(sender="SEEK <alerts@seek.com.au>", subject="New SEEK jobs", body=bad_html, html=True),
            trusted_senders=["seek.com.au"],
        )
        assert jobs_bad == []
        assert metadata_route.call_count == 0


def test_imap_alerts_dmarc_fail_rejected_and_auth_unknown_logged(caplog):
    html = '<a href="https://www.seek.com.au/job/12345678">Data Analyst</a> Quantium Sydney NSW'
    spoof = make_email(
        sender="SEEK <alerts@seek.com.au>",
        subject="New SEEK jobs",
        body=html,
        html=True,
        headers={"Authentication-Results": "mx.google.com; dmarc=fail header.from=seek.com.au; spf=fail"},
    )
    assert parse_alert_email(spoof, trusted_senders=["seek.com.au"]) == []

    unknown = make_email(
        sender="SEEK <alerts@seek.com.au>",
        subject="New SEEK jobs",
        body=html,
        html=True,
    )
    with caplog.at_level("INFO"):
        jobs = parse_alert_email(unknown, trusted_senders=["seek.com.au"])
    assert len(jobs) == 1
    assert any("auth_unknown" in rec.message for rec in caplog.records)

    msg = email.message_from_bytes(unknown)
    result = evaluate_sender_auth(msg, "seek.com.au")
    assert result[0] == "unverified" and result[3] is True


# ---------------------------------------------------------------------------
# Security / cursor / prep-pack regression tests (P0-P2 review fixes)
# ---------------------------------------------------------------------------


def test_outcome_failed_parse_and_processing_keep_cursor_before_failed_uid(
    store, cfg, monkeypatch
):
    import jobsearch.ingest.imap_outcomes as mod

    emails = [
        make_email(
            sender="Arctic Shores <noreply@arcticshores.com>",
            subject=f"Invitation to complete your online assessment {i}",
            body=(
                "You have been invited to complete an online assessment. "
                "Please complete it by Friday, 2 January 2027 at 5:00 PM AEDT. "
                f"Start here: https://assessment.arcticshores.com/start/abc{i}"
            ),
            message_id=f"<cursor-{i}@arcticshores.com>",
            headers={
                "Authentication-Results": "mx.google.com; dmarc=pass header.from=arcticshores.com; dkim=pass header.d=arcticshores.com"
            },
        )
        for i in range(1, 4)
    ]
    real_analyze = mod._analyze_inbound_message
    calls = {"n": 0}

    def flaky_analyze(raw, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("simulated parse failure")
        return real_analyze(raw, **kwargs)

    monkeypatch.setattr(mod, "_analyze_inbound_message", flaky_analyze)
    fake = FakeIMAP(emails)
    summary = run_outcome_watch(cfg, store, imap_client=fake)
    assert summary["last_uid"] == 1
    assert store.get_kv("imap_outcomes:cursor:INBOX")["last_uid"] == 1
    assert any("uid_2_parse_error" in e for e in summary["errors"])

    # Retry with same client/UIDVALIDITY processes UID 2 then 3 successfully.
    monkeypatch.setattr(mod, "_analyze_inbound_message", real_analyze)
    summary2 = run_outcome_watch(cfg, store, imap_client=fake)
    assert summary2["last_uid"] == 3
    assert store.get_kv("imap_outcomes:cursor:INBOX")["last_uid"] == 3


def test_outcome_processing_db_error_does_not_advance_cursor(store, cfg, monkeypatch):
    import jobsearch.ingest.imap_outcomes as mod

    emails = [
        make_email(
            sender="SHL <support@shl.com>",
            subject="Assessment invitation",
            body="Please complete the online assessment by 15 January 2027.",
            message_id=f"<proc-{i}@shl.com>",
            headers={"Authentication-Results": "mx.google.com; dmarc=pass header.from=shl.com"},
        )
        for i in range(1, 3)
    ]
    real_process = mod._process_parsed_email
    seen = {"n": 0}

    def flaky_process(*args, **kwargs):
        seen["n"] += 1
        if seen["n"] == 2:
            raise RuntimeError("simulated DB write failure")
        return real_process(*args, **kwargs)

    monkeypatch.setattr(mod, "_process_parsed_email", flaky_process)
    fake = FakeIMAP(emails)
    summary = run_outcome_watch(cfg, store, imap_client=fake)
    assert summary["last_uid"] == 1
    assert store.get_kv("imap_outcomes:cursor:INBOX")["last_uid"] == 1
    assert any("uid_2_process_error" in e for e in summary["errors"])


def test_imap_alerts_parse_failure_does_not_advance_uid_cursor(store, monkeypatch):
    import jobsearch.ingest.imap_alerts as mod

    emails = [
        make_email(
            sender="SEEK <alerts@seek.com.au>",
            subject="New SEEK jobs",
            body=f'<a href="https://www.seek.com.au/job/1234567{i}">Data Analyst</a> Quantium Sydney NSW',
            html=True,
        )
        for i in range(1, 3)
    ]
    real_parse = mod.parse_alert_email
    calls = {"n": 0}

    def flaky_parse(raw, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("simulated alert parse failure")
        return real_parse(raw, **kwargs)

    monkeypatch.setattr(mod, "parse_alert_email", flaky_parse)
    fake = FakeIMAP(emails)
    src = ImapAlertsSource("imap_alerts", {}, store=store, imap_client=fake)
    jobs = src.fetch()
    assert len(jobs) == 1
    assert store.get_kv("imap_alerts:cursor:INBOX")["last_uid"] == 1


def test_dmarc_fail_shl_creates_zero_assessments_and_zero_alerts(store, cfg):
    app_id, _job_id = insert_job_app(
        store, company="Acme", title="Graduate Data Analyst", status="submitted"
    )
    raw = make_email(
        sender="SHL <support@shl.com>",
        subject="Acme has invited you to take the Graduate Data Analyst assessment",
        body=(
            "Acme has invited you to take the Graduate Data Analyst assessment. "
            "Please complete the online assessment by 15 January 2027 at 5:00 PM AEDT. "
            "Start: https://www.shl.com/shldirect/start/abc123"
        ),
        headers={
            "Authentication-Results": "mx.google.com; dmarc=fail header.from=shl.com; spf=fail"
        },
    )
    res = classify_inbound_email(raw)
    assert res["classification"] == "assessment_urgent"
    assert res["auth_unverified"] is True

    summary = run_outcome_watch(cfg, store, imap_client=FakeIMAP([raw]))
    result = summary["results"][0]
    assert result["auth_unverified"] is True
    assert result["auth_blocked"] is True
    assert result["alerts"] == 0
    assert fetch_all_outbox(store) == []
    with store.read_conn() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM application_assessments").fetchone()["n"] == 0
    assert store.get_application(app_id)["status"] == "submitted"


def test_forged_secondary_auth_header_and_arc_cannot_bypass_topmost_failure():
    raw = (
        "From: SHL <support@shl.com>\r\n"
        "To: candidate@example.com\r\n"
        "Subject: Assessment invitation\r\n"
        "Date: Wed, 30 Dec 2026 10:00:00 +0000\r\n"
        "Authentication-Results: mx.google.com; dmarc=fail header.from=shl.com; spf=fail\r\n"
        "Authentication-Results: forged.local; dmarc=pass header.from=shl.com\r\n"
        "ARC-Authentication-Results: mx.google.com; dmarc=pass header.from=shl.com\r\n"
        "MIME-Version: 1.0\r\n"
        "Content-Type: text/plain; charset=utf-8\r\n"
        "\r\n"
        "Please complete the online assessment by 15 January 2027.\r\n"
    ).encode("utf-8")
    msg = email.message_from_bytes(raw)
    result = evaluate_sender_auth(msg, "shl.com")
    assert result[0] == "unverified"
    assert result[1] is False
    assert result[2] == "dmarc_fail"

    classified = classify_inbound_email(raw)
    assert classified["auth_unverified"] is True
    assert classified["auth_verified"] is False

    # ARC-only header is never trusted as Authentication-Results.
    arc_only = (
        "From: SHL <support@shl.com>\r\n"
        "To: candidate@example.com\r\n"
        "Subject: Assessment invitation\r\n"
        "Date: Wed, 30 Dec 2026 10:00:00 +0000\r\n"
        "ARC-Authentication-Results: mx.google.com; dmarc=pass header.from=shl.com\r\n"
        "MIME-Version: 1.0\r\n"
        "Content-Type: text/plain; charset=utf-8\r\n"
        "\r\n"
        "Please complete the online assessment by 15 January 2027.\r\n"
    ).encode("utf-8")
    arc_result = evaluate_sender_auth(email.message_from_bytes(arc_only), "shl.com")
    assert arc_result[0] == "unverified" and arc_result[3] is True


def test_provider_from_links_uses_parsed_host_not_query_substring():
    assert _provider_from_links(["https://evil.example/?ref=shl.com"]) is None
    assert _provider_from_links(["https://notshl.com/start"]) is None
    assert _provider_from_links(["https://shl.com.evil.example/start"]) is None
    assert _provider_from_links(["https://www.shl.com/shldirect/start"]) == "SHL"
    assert _provider_from_links(["https://codesignal.com/test/abc"]) == "CodeSignal"

    raw = make_email(
        sender="Unknown <noreply@unknown.example>",
        subject="Quick question",
        body="See https://evil.example/?ref=shl.com for details.",
        headers={"Authentication-Results": "mx.google.com; dmarc=pass header.from=unknown.example"},
    )
    res = classify_inbound_email(raw)
    assert res["provider"] != "SHL"
    assert res["classification"] != "assessment_urgent"


def test_auth_unknown_fails_closed_unless_explicitly_allowed(tmp_path):
    body = (
        "SHL has invited you to take the Graduate Data Analyst assessment. "
        "Please complete the online assessment by 15 January 2027. "
        "Start: https://www.shl.com/shldirect/start/abc123"
    )
    raw = make_email(
        sender="SHL <support@shl.com>",
        subject="SHL has invited you to take the Graduate Data Analyst assessment",
        body=body,
    )
    res = classify_inbound_email(raw)
    assert res["auth_unknown"] is True
    assert res["auth_verified"] is False

    cfg_block = load_runtime_config(home=tmp_path / "blocked")
    store_block = JobStore(cfg_block.db_path)
    summary = run_outcome_watch(cfg_block, store_block, imap_client=FakeIMAP([raw]))
    assert summary["results"][0]["auth_blocked"] is True
    assert fetch_all_outbox(store_block) == []
    with store_block.read_conn() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM application_assessments").fetchone()["n"] == 0

    cfg_allow = load_runtime_config(home=tmp_path / "allowed")
    cfg_allow.pipeline.setdefault("outcomes", {})["allow_unauthenticated_local"] = True
    store_allow = JobStore(cfg_allow.db_path)
    summary2 = run_outcome_watch(cfg_allow, store_allow, imap_client=FakeIMAP([raw]))
    result = summary2["results"][0]
    assert result["auth_blocked"] is False
    assert result["classification"] == "assessment_urgent"
    rows = fetch_all_outbox(store_allow)
    assert len(rows) == 1 and rows[0]["title"].startswith("[P0 URGENT OA]")


def test_verified_shl_oa_matches_job_generates_prep_pack_and_alert_path(store, cfg):
    _app_id, job_id = insert_job_app(
        store, company="Acme", title="Graduate Data Analyst", status="submitted"
    )
    raw = make_email(
        sender="Acme <support@shl.com>",
        subject="Acme has invited you to take the Graduate Data Analyst assessment",
        body=(
            "Acme has invited you to take the Graduate Data Analyst assessment. "
            "Please complete the online assessment by 15 January 2027 at 5:00 PM AEDT. "
            "Start: https://www.shl.com/shldirect/start/abc123"
        ),
        headers={
            "Authentication-Results": "mx.google.com; dmarc=pass header.from=shl.com; dkim=pass header.d=shl.com"
        },
    )
    res = classify_inbound_email(raw)
    assert res["classification"] == "assessment_urgent"
    assert res["provider"] == "SHL"

    summary = run_outcome_watch(cfg, store, imap_client=FakeIMAP([raw]))
    result = summary["results"][0]
    assert result["classification"] == "assessment_urgent"
    assert result["match_status"] == "matched", result
    assert result["matched_job_id"] == job_id
    expected = cfg.artifacts_dir / f"job_{job_id}" / "prep_pack_oa.md"
    assert expected.exists()
    assert "SHL" in expected.read_text(encoding="utf-8")
    rows = fetch_all_outbox(store)
    assert len(rows) == 1
    assert rows[0]["title"].startswith("[P0 URGENT OA]")
    assert f"Prep pack: {expected}" in rows[0]["body"]


def test_verified_interview_invite_generates_prep_pack_interview(store, cfg):
    _app_id, job_id = insert_job_app(
        store, company="Skydio", title="Autonomy Engineer Intern", status="submitted"
    )
    raw = make_email(
        sender="Jordan Lee <jordan.lee@skydio.com>",
        subject="Skydio - Interview invitation for Autonomy Engineer Intern",
        body=(
            "Hi,\nWe would love to chat with you for a 45-minute phone screen. "
            "Please select a time here: https://calendly.com/skydio-recruiting/phone-screen\n"
            "Best,\nJordan"
        ),
        headers={
            "Authentication-Results": "mx.google.com; dmarc=pass header.from=skydio.com; dkim=pass header.d=skydio.com"
        },
    )
    summary = run_outcome_watch(cfg, store, imap_client=FakeIMAP([raw]))
    result = summary["results"][0]
    assert result["classification"] == "interview_invite"
    assert result["matched_job_id"] == job_id
    expected = cfg.artifacts_dir / f"job_{job_id}" / "prep_pack_interview.md"
    assert expected.exists()
    rows = fetch_all_outbox(store)
    assert len(rows) == 1
    assert rows[0]["title"].startswith("[P0 INTERVIEW INVITE]")
    assert f"Prep pack: {expected}" in rows[0]["body"]
