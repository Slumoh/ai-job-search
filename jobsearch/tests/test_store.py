"""Unit tests for Milestone 0 core contracts: models, config versioning, and SQLite WAL JobStore."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from jobsearch.config import load_runtime_config
from jobsearch.db.store import JobStore
from jobsearch.models import AutonomyMode, CandidateProfile


def test_runtime_config_loads_defaults_and_versions(tmp_path: Path) -> None:
    cfg = load_runtime_config(home=tmp_path)
    assert cfg.autonomy_mode == AutonomyMode.APPROVAL_REQUIRED
    assert cfg.delivery_channel == "telegram"
    assert len(cfg.policy_version) == 12
    assert len(cfg.rubric_version) == 12
    assert len(cfg.profile_version) == 12

    profile = cfg.load_profile()
    assert isinstance(profile, CandidateProfile)
    assert profile.has_placeholders() is True
    assert "exp_01_b1" in profile.all_evidence_map()
    assert "proj_01_b1" in profile.all_evidence_map()


def test_store_repost_preserves_first_seen_at(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "state" / "jobsearch.db")
    job_id_1, is_new_1, is_repost_1 = store.upsert_job_and_sighting(
        canonical_key="ats:greenhouse:quantium:111",
        canonical_url="https://boards.greenhouse.io/quantium/jobs/111",
        apply_url="https://boards.greenhouse.io/quantium/jobs/111",
        company="Quantium",
        company_norm="quantium",
        title="Junior Data Analyst",
        title_norm="junior data analyst",
        location="Sydney, NSW",
        remote_mode="hybrid",
        employment_type="fulltime",
        seniority="entry",
        salary_min=70000,
        salary_max=80000,
        salary_currency="AUD",
        salary_period="yearly",
        posted_at="2026-12-20T00:00:00+00:00",
        deadline_at=None,
        description_md="SQL and Python analytics role.",
        description_hash="hash1",
        language="en",
        ats_vendor="greenhouse",
        ats_slug="quantium",
        ats_job_id="111",
        is_direct_employer=True,
        applicant_count=None,
        source_id="greenhouse:quantium",
        external_key="111",
        source_job_id="111",
        raw_url="https://boards.greenhouse.io/quantium/jobs/111",
    )
    assert is_new_1 is True
    assert is_repost_1 is False
    original = store.get_job(job_id_1)
    assert original is not None
    orig_first_seen = original["first_seen_at"]

    # Same company+title, DIFFERENT URL/key -> must cluster as repost & NOT reset first_seen_at
    job_id_2, is_new_2, is_repost_2 = store.upsert_job_and_sighting(
        canonical_key="ats:greenhouse:quantium:222",
        canonical_url="https://boards.greenhouse.io/quantium/jobs/222",
        apply_url="https://boards.greenhouse.io/quantium/jobs/222",
        company="Quantium",
        company_norm="quantium",
        title="Junior Data Analyst",
        title_norm="junior data analyst",
        location="Sydney, NSW",
        remote_mode="hybrid",
        employment_type="fulltime",
        seniority="entry",
        salary_min=None,
        salary_max=None,
        salary_currency=None,
        salary_period=None,
        posted_at="2026-12-30T00:00:00+00:00",
        deadline_at=None,
        description_md="SQL and Python analytics role.",
        description_hash="hash1",
        language="en",
        ats_vendor="greenhouse",
        ats_slug="quantium",
        ats_job_id="222",
        is_direct_employer=True,
        applicant_count=None,
        source_id="greenhouse:quantium",
        external_key="222",
        source_job_id="222",
        raw_url="https://boards.greenhouse.io/quantium/jobs/222",
    )
    assert job_id_2 == job_id_1
    assert is_new_2 is False
    assert is_repost_2 is True

    updated = store.get_job(job_id_1)
    assert updated is not None
    assert updated["first_seen_at"] == orig_first_seen
    assert updated["repost_count"] == 1


def test_store_leases_reclaim_expired_and_prevent_double_claim(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "jobsearch.db")
    jid, _, _ = store.upsert_job_and_sighting(
        canonical_key="url:abc",
        canonical_url="https://example.com/job/1",
        apply_url="https://example.com/job/1",
        company="Acme",
        company_norm="acme",
        title="Data Coordinator",
        title_norm="data coordinator",
        location="Remote",
        remote_mode="remote",
        employment_type=None,
        seniority=None,
        salary_min=None,
        salary_max=None,
        salary_currency=None,
        salary_period=None,
        posted_at=None,
        deadline_at=None,
        description_md="Clean CSV data.",
        description_hash="h",
        language="en",
        ats_vendor=None,
        ats_slug=None,
        ats_job_id=None,
        is_direct_employer=True,
        applicant_count=None,
        source_id="test",
        external_key="1",
        source_job_id="1",
        raw_url="https://example.com/job/1",
    )
    store.update_job_fields(jid, pipeline_state="t1_pending")

    first = store.claim_jobs_for_state(
        from_state="t1_pending", to_state="t1_scoring", lease_owner="w1", limit=5
    )
    assert len(first) == 1
    assert first[0]["id"] == jid

    # Second concurrent worker gets nothing
    second = store.claim_jobs_for_state(
        from_state="t1_pending", to_state="t1_scoring", lease_owner="w2", limit=5
    )
    assert second == []

    # Force lease expiration -> next claim reclaims cleanly
    past = (datetime.now(timezone.utc) - timedelta(minutes=15)).replace(microsecond=0).isoformat()
    store.update_job_fields(jid, lease_expires_at=past)
    reclaimed = store.claim_jobs_for_state(
        from_state="t1_pending", to_state="t1_scoring", lease_owner="w3", limit=5
    )
    assert len(reclaimed) == 1
    assert reclaimed[0]["lease_owner"] == "w3"


def test_store_idempotency_outbox_killswitch_and_backup(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "jobsearch.db")
    assert store.is_paused() is False
    store.set_paused(True, actor="user", reason="vacation")
    assert store.is_paused() is True

    # Outbox dedupe
    m1 = store.enqueue_outbox(
        dedupe_key="approve:1", channel="telegram", severity="approval", title="T", body="B"
    )
    m2 = store.enqueue_outbox(
        dedupe_key="approve:1", channel="telegram", severity="approval", title="T", body="B"
    )
    assert m1 is not None
    assert m2 is None

    # Online WAL backup
    bak = store.backup_to(tmp_path / "backups" / "backup.db")
    assert bak.exists()
    bak_store = JobStore(bak)
    assert bak_store.is_paused() is True
