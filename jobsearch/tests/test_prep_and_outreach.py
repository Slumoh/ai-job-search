"""Tests for AU OA/Interview Prep Packs and Spam Act-compliant outreach helpers."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

import pytest
import yaml

from jobsearch.config import load_runtime_config, load_yaml
from jobsearch.db.store import JobStore
from jobsearch.models import (
    CandidateEducation,
    CandidateExperience,
    CandidateProfile,
    CandidateProject,
    EvidenceItem,
    ScreeningAnswerBank,
)
from jobsearch.tailor.outreach_helper import (
    MAX_TOUCHES,
    OPT_OUT_LINE,
    SENDABLE_STATUSES,
    build_compliant_outreach_draft,
    build_contact_discovery_pack,
    emit_due_outreach_followups,
    extract_ad_contacts,
    is_outreach_allowed,
    record_outreach_opt_out,
)
from jobsearch.tailor.pipeline import render_and_qa_job
from jobsearch.tailor.prep_pack import (
    AU_EMPLOYER_PLAYBOOKS,
    EMPLOYER_PLAYBOOKS,
    INTEGRITY_NOTE,
    PLATFORMS,
    detect_role_family,
    generate_prep_pack,
    infer_vendor_from_text,
    lookup_employer_playbook,
    normalize_vendor,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
RUBRIC = load_yaml(REPO_ROOT / "config" / "rubric.yaml")

JOB_DESCRIPTION = (
    "We are seeking a Junior Data Analyst to support pricing and commercial reporting. "
    "You will use SQL, Python, Excel and Power BI to clean operational data, build dashboards, "
    "analyse price elasticity, and maintain CRM data quality. Econometrics and market research "
    "skills are a plus. Familiarity with Tableau and Snowflake is desirable."
)


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------
def make_profile(**overrides: Any) -> CandidateProfile:
    data: dict[str, Any] = {
        "name": "Jane Doe",
        "email": "jane.doe@university.edu",
        "phone": "+61 400 123 456",
        "city": "Sydney",
        "state": "NSW",
        "country": "Australia",
        "timezone": "Australia/Sydney",
        "linkedin_url": "https://linkedin.com/in/janedoe",
        "github_url": "https://github.com/janedoe",
        "headline": "Bachelor of Commerce (Economics & Data Analytics) student | SQL, Python, Excel, BI",
        "page_format": "A4",
        "max_cv_pages": 1,
        "summary_variants": {
            "gateway_data_commercial": (
                "Bachelor of Commerce student majoring in Economics and Data Analytics with "
                "hands-on experience building SQL, Python, Excel, and BI reporting workflows "
                "for commercial and operational decision-making."
            )
        },
        "education": [
            CandidateEducation(
                id="edu_bcom",
                degree="Bachelor of Commerce (Majors: Economics & Data Analytics)",
                institution="University of Sydney",
                location="Sydney, NSW",
                start_date="2024",
                expected_graduation="2027",
                relevant_coursework=[
                    "Econometrics & Causal Inference",
                    "Applied Data Analytics & Visualisation",
                    "Database Management (SQL)",
                ],
            )
        ],
        "experience": [
            CandidateExperience(
                id="exp_01",
                company="Campus Retail Society",
                role="Data & Reporting Assistant",
                location="Sydney, NSW",
                start_date="2025-02",
                end_date="Present",
                bullets=[
                    EvidenceItem(
                        id="exp_01_b1",
                        category="experience",
                        text=(
                            "Cleaned and reconciled weekly operational spreadsheets across 1,200+ "
                            "records in Excel, cutting reporting turnaround time by 35%."
                        ),
                        tags=["excel", "data quality", "reporting"],
                        metrics=["1,200+ records", "35%"],
                    ),
                    EvidenceItem(
                        id="exp_01_b2",
                        category="experience",
                        text=(
                            "Built repeatable summary dashboards tracking customer demand, pricing "
                            "variance, and weekly revenue trends for team leads."
                        ),
                        tags=["dashboard", "pricing", "commercial", "reporting"],
                        metrics=["weekly revenue trends"],
                    ),
                ],
            )
        ],
        "projects": [
            CandidateProject(
                id="proj_01",
                name="Australian Retail Demand & Pricing Elasticity Analysis",
                url="https://github.com/janedoe/retail-pricing-analytics",
                tech=["Python", "SQL", "Power BI", "pandas"],
                tags=["economics", "pricing", "sql", "python", "power bi"],
                summary="End-to-end econometric and BI analysis of category price elasticity.",
                bullets=[
                    EvidenceItem(
                        id="proj_01_b1",
                        category="project",
                        text=(
                            "Queried and joined 250k transaction rows in SQL and Python "
                            "(pandas/statsmodels) to estimate category-level price elasticity."
                        ),
                        tags=["sql", "python", "econometrics", "pricing"],
                        metrics=["250k transaction rows"],
                    ),
                    EvidenceItem(
                        id="proj_01_b2",
                        category="project",
                        text=(
                            "Published an interactive Power BI dashboard surfacing margin-at-risk "
                            "SKUs and weekly demand variance."
                        ),
                        tags=["power bi", "dashboard", "demand planning", "commercial"],
                        metrics=[],
                    ),
                ],
            ),
            CandidateProject(
                id="proj_02",
                name="Automated CRM & Master-Data Hygiene Pipeline",
                url="https://github.com/janedoe/crm-data-hygiene",
                tech=["Python", "SQLite", "Excel"],
                tags=["data ops", "data quality", "crm", "automation"],
                summary="Deterministic deduplication, schema validation and exception reporting.",
                bullets=[
                    EvidenceItem(
                        id="proj_02_b1",
                        category="project",
                        text=(
                            "Automated duplicate detection, address normalisation, and missing-field "
                            "alerts across 15k synthetic CRM account records."
                        ),
                        tags=["data quality", "crm", "automation", "python"],
                        metrics=["15k records"],
                    )
                ],
            ),
        ],
        "skills": {
            "Data & Analytics": [
                "SQL (PostgreSQL, SQLite)",
                "Python (pandas, NumPy, statsmodels)",
                "Excel (XLOOKUP, PivotTables, Power Query, financial modelling)",
                "Power BI",
            ],
            "Business & Operations": [
                "Data Cleaning & QA",
                "KPI Reporting & Dashboards",
                "Pricing & Demand Analysis",
                "Economic & Market Research",
            ],
        },
        "answer_bank": ScreeningAnswerBank(),
        "languages": ["English"],
    }
    data.update(overrides)
    return CandidateProfile.model_validate(data)


def make_runtime_config(
    tmp_path: Path, profile: CandidateProfile | None = None
) -> Any:
    profile = profile or make_profile()
    home = tmp_path / "home"
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "profile.yaml").write_text(
        yaml.safe_dump(profile.model_dump(mode="json"), sort_keys=False), encoding="utf-8"
    )
    (cfg_dir / "rubric.yaml").write_text(yaml.safe_dump(RUBRIC, sort_keys=False), encoding="utf-8")
    pipeline_data = {
        "autonomy": {"mode": "approval_required"},
        "notifications": {"channel": "telegram"},
        "browser": {"chromium_executable": str(tmp_path / "no-such-chromium")},
    }
    (cfg_dir / "pipeline.yaml").write_text(
        yaml.safe_dump(pipeline_data, sort_keys=False), encoding="utf-8"
    )
    (cfg_dir / "sources.yaml").write_text("sources: {}\n", encoding="utf-8")
    return load_runtime_config(home=home, config_dir=cfg_dir)


def insert_job(
    store: JobStore,
    *,
    key: str,
    title: str,
    company: str,
    description: str,
    apply_url: str | None = None,
) -> int:
    job_id, _, _ = store.upsert_job_and_sighting(
        canonical_key=key,
        canonical_url=f"https://jobs.example.test/{key}",
        apply_url=apply_url or f"https://jobs.example.test/{key}/apply",
        company=company,
        company_norm=company.lower(),
        title=title,
        title_norm=title.lower(),
        location="Sydney, NSW",
        remote_mode="onsite",
        employment_type="full_time",
        seniority="junior",
        salary_min=65000,
        salary_max=75000,
        salary_currency="AUD",
        salary_period="yearly",
        posted_at=None,
        deadline_at=None,
        description_md=description,
        description_hash="hash-" + key,
        language="en",
        ats_vendor="greenhouse",
        ats_slug="acme",
        ats_job_id=key,
        is_direct_employer=True,
        applicant_count=None,
        source_id="greenhouse",
        external_key="ext-" + key,
        source_job_id=key,
        raw_url=f"https://jobs.example.test/{key}",
    )
    return job_id


def _subtract_business_days(dt: datetime, days: int) -> datetime:
    current = dt
    removed = 0
    while removed < days:
        current -= timedelta(days=1)
        if current.weekday() < 5:
            removed += 1
    return current


# ---------------------------------------------------------------------------
# 1. AU employer assessment playbook
# ---------------------------------------------------------------------------
def test_au_employer_playbook_covers_all_required_employers_and_confidence_labels() -> None:
    required = {
        "deloitte",
        "ey",
        "kpmg",
        "pwc",
        "commbank",
        "nab",
        "anz",
        "westpac",
        "macquarie",
        "quantium",
        "canva",
        "atlassian",
        "xero",
        "woolworths",
        "coles",
        "telstra",
        "rba",
        "treasury",
        "aps",
        "frontier_economics",
        "taylor_fry",
        "nous",
    }
    assert required <= set(AU_EMPLOYER_PLAYBOOKS)
    assert EMPLOYER_PLAYBOOKS is AU_EMPLOYER_PLAYBOOKS
    allowed_confidence = {"Confirmed", "Described", "Reported"}

    expected_vendors = {
        "deloitte": "Cappfinity",
        "ey": "Cappfinity",
        "kpmg": "Criteria Corp",
        "xero": "HackerRank",
        "telstra": "HireVue",
    }
    for key, pb in AU_EMPLOYER_PLAYBOOKS.items():
        assert pb["id"] == key
        assert pb["confidence"] in allowed_confidence, key
        assert pb["funnel"], key
        assert "stages" in pb and "oa" in pb["stages"], key
        for stage_name, stage in pb["stages"].items():
            assert stage["confidence"] in allowed_confidence, (key, stage_name)
            assert stage["format"], (key, stage_name)
        for src in pb.get("sources", []):
            assert src["label"] and src["url"].startswith("http")
            assert src["checked_at"] == "2026-12-31"

    for key, vendor in expected_vendors.items():
        assert AU_EMPLOYER_PLAYBOOKS[key]["stages"]["oa"]["vendor"] == vendor

    assert AU_EMPLOYER_PLAYBOOKS["deloitte"]["stages"]["oa"]["confidence"] == "Confirmed"
    assert AU_EMPLOYER_PLAYBOOKS["ey"]["stages"]["oa"]["confidence"] == "Confirmed"
    assert AU_EMPLOYER_PLAYBOOKS["kpmg"]["stages"]["oa"]["confidence"] == "Confirmed"
    kpmg_oa = AU_EMPLOYER_PLAYBOOKS["kpmg"]["stages"]["oa"]
    assert kpmg_oa["deadline_hours"] == 48
    assert len(kpmg_oa["components"]) == 2
    assert kpmg_oa["retake_valid_months"] == 12

    pwc_oa = AU_EMPLOYER_PLAYBOOKS["pwc"]["stages"]["oa"]
    assert pwc_oa["confidence"] == "Described"
    assert pwc_oa["vendor"] is None
    assert pwc_oa["deadline_hours"] == 48
    assert len(pwc_oa["components"]) == 4

    assert AU_EMPLOYER_PLAYBOOKS["commbank"]["stages"]["oa"]["deadline_hours"] == 48
    assert AU_EMPLOYER_PLAYBOOKS["westpac"]["stages"]["oa"]["deadline_hours"] == 48
    assert AU_EMPLOYER_PLAYBOOKS["nab"]["confidence"] == "Reported"
    assert AU_EMPLOYER_PLAYBOOKS["quantium"]["stages"]["oa"]["vendor"] is None
    assert AU_EMPLOYER_PLAYBOOKS["telstra"]["stages"]["oa"]["vendor"] == "HireVue"
    assert AU_EMPLOYER_PLAYBOOKS["telstra"]["stages"]["oa"]["confidence"] == "Confirmed"

    assert lookup_employer_playbook("Deloitte Australia")["id"] == "deloitte"
    assert lookup_employer_playbook("Commonwealth Bank")["id"] == "commbank"
    assert lookup_employer_playbook("Reserve Bank of Australia")["id"] == "rba"
    assert lookup_employer_playbook("TELSTRA")["id"] == "telstra"
    assert lookup_employer_playbook("Taylor Fry")["id"] == "taylor_fry"
    assert lookup_employer_playbook("Totally Unknown SME Pty Ltd") is None

    assert infer_vendor_from_text("https://app.hirevue.com/invite/abc") == "HireVue"
    assert infer_vendor_from_text("Invitation from criteriacorp.com Cognify") == "Criteria Corp"
    assert infer_vendor_from_text("Candidate Zone by Cappfinity") == "Cappfinity"
    assert normalize_vendor("criteria") == "Criteria Corp"
    assert normalize_vendor("hirevue.com") == "HireVue"

    assert detect_role_family("SQL, Python, Power BI dashboard role") == "data_analytics"
    assert detect_role_family("economics policy econometrics regulatory role") == "economics_policy"
    assert "hirevue" in PLATFORMS


# ---------------------------------------------------------------------------
# 2. Prep pack generation, rendering + DB persistence
# ---------------------------------------------------------------------------
def test_generate_prep_pack_deloitte_cappfinity_renders_and_persists(tmp_path: Path) -> None:
    profile = make_profile()
    cfg = make_runtime_config(tmp_path, profile)
    store = JobStore(cfg.db_path)
    job_id = insert_job(
        store,
        key="deloitte-grad",
        title="Graduate Analyst - Data & Analytics",
        company="Deloitte",
        description=JOB_DESCRIPTION,
    )

    path, summary = generate_prep_pack(job_id, cfg, store, stage="oa")
    expected_path = cfg.artifacts_dir / f"job_{job_id}" / "prep_pack_oa.md"
    assert path == expected_path
    assert path.exists()
    assert summary["vendor"] == "Cappfinity"
    assert summary["playbook_vendor"] == "Cappfinity"
    assert summary["vendor_confidence"] == "Confirmed"
    assert summary["vendor_source"] == "employer_playbook"
    assert summary["playbook_id"] == "deloitte"
    assert summary["role_family"] == "data_analytics"
    assert summary["stories_count"] >= 2
    assert summary["gap_bridges_count"] >= 1
    assert "Tableau" in summary["gap_keywords"]
    assert summary["document_id"] > 0

    text = path.read_text(encoding="utf-8")
    assert "# OA & Interview Prep Pack - Deloitte | Graduate Analyst - Data & Analytics" in text
    assert "Cappfinity" in text
    assert "Confirmed" in text
    assert "Do not over-polish Deloitte answers" in text
    assert "SQL window functions, CTEs and JOINs drill" in text
    assert "Excel XLOOKUP, PivotTable and driver-based modelling drill" in text
    assert "Power BI dashboard & commercial interpretation drill" in text
    assert "Commercial pricing & economics mini-case" in text
    assert "proj_01_b1" in text
    assert "Queried and joined 250k transaction rows" in text
    assert "exp_01_b1" in text
    assert "Tableau" in text
    assert "Do not claim hands-on Tableau experience" in text
    assert "Do not claim hands-on Snowflake experience" in text
    assert INTEGRITY_NOTE in text
    assert "This pack is for practice only" in text
    assert "[YOUR_" not in text
    assert "{{" not in text

    doc = store.get_latest_document(job_id, "prep_pack")
    assert doc is not None
    assert doc["job_id"] == job_id
    assert doc["kind"] == "prep_pack"
    assert doc["template_name"] == "prep_pack"
    assert doc["file_path"] == str(path)
    assert doc["qa_passed"] == 1
    assert doc["content_hash"] == hashlib.sha256(path.read_bytes()).hexdigest()

    with store.read_conn() as conn:
        events = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM events WHERE job_id = ? ORDER BY id", (job_id,)
            ).fetchall()
        ]
    assert any(e["event_type"] == "prep_pack.generated" for e in events)

    # Second stage creates a separate pack and bumps document versions.
    path2, summary2 = generate_prep_pack(job_id, cfg, store, stage="video")
    assert path2.name == "prep_pack_video.md"
    assert summary2["document_id"] != summary["document_id"]
    assert store.get_latest_document(job_id, "prep_pack")["version"] == 2
    assert "Pre-recorded video" in path2.read_text(encoding="utf-8")


def test_generate_prep_pack_vendor_override_precedence(tmp_path: Path) -> None:
    profile = make_profile()
    cfg = make_runtime_config(tmp_path, profile)
    store = JobStore(cfg.db_path)
    job_id = insert_job(
        store,
        key="kpmg-grad",
        title="Graduate Analyst",
        company="KPMG",
        description=JOB_DESCRIPTION,
    )

    default_path, default_summary = generate_prep_pack(job_id, cfg, store, stage="oa")
    assert default_summary["vendor"] == "Criteria Corp"
    assert default_summary["vendor_source"] == "employer_playbook"
    assert "Criteria Corp game-based cognitive drill" in default_path.read_text(encoding="utf-8")

    override_path, override_summary = generate_prep_pack(
        job_id,
        cfg,
        store,
        stage="oa",
        vendor_override="hirevue.com",
        deadline_iso="2027-01-08T17:00:00+11:00",
    )
    assert override_summary["vendor"] == "HireVue"
    assert override_summary["playbook_vendor"] == "Criteria Corp"
    assert override_summary["vendor_source"] == "email_override"
    assert override_summary["vendor_confidence"] == "Confirmed"
    assert override_summary["stage_confidence"] == "Confirmed"
    assert override_summary["vendor_override"] == "hirevue.com"
    assert override_summary["deadline_iso"] == "2027-01-08T17:00:00+11:00"

    text = override_path.read_text(encoding="utf-8")
    assert "Invite email override: HireVue confirmed from the invite email" in text
    assert "HireVue 3-question STAR timing drill" in text
    assert "CriteriaCorp: two assessments" not in text
    assert "2027-01-08T17:00:00+11:00" in text
    # Email override replaces playbook OA stage vendor in the funnel.
    assert "HireVue (email override) assessments" in text


def test_generate_prep_pack_quantium_telstra_and_unknown_sme_fallback(tmp_path: Path) -> None:
    # Quantium: analytics-heavy SQL/Python drills, no claimed vendor.
    cfg = make_runtime_config(tmp_path / "q", make_profile())
    store = JobStore(cfg.db_path)
    q_id = insert_job(
        store,
        key="quantium-grad",
        title="Analytics Graduate",
        company="Quantium",
        description=JOB_DESCRIPTION,
    )
    q_path, q_summary = generate_prep_pack(q_id, cfg, store, stage="oa")
    q_text = q_path.read_text(encoding="utf-8")
    assert q_summary["playbook_id"] == "quantium"
    assert q_summary["vendor"] is None
    assert q_summary["vendor_confidence"] == "Reported"
    assert "SQL window functions, CTEs and JOINs drill" in q_text
    assert "Python/pandas cleaning, merge and aggregation drill" in q_text
    assert "Commercial pricing & economics mini-case" in q_text
    assert "does not publish assessment stages" in q_text
    assert "Reported" in q_text

    # Telstra: Confirmed HireVue 3-question STAR timing.
    cfg_t = make_runtime_config(tmp_path / "t", make_profile())
    store_t = JobStore(cfg_t.db_path)
    t_id = insert_job(
        store_t,
        key="telstra-grad",
        title="Graduate Data Analyst",
        company="Telstra",
        description=JOB_DESCRIPTION,
    )
    t_path, t_summary = generate_prep_pack(t_id, cfg_t, store_t, stage="oa")
    t_text = t_path.read_text(encoding="utf-8")
    assert t_summary["vendor"] == "HireVue"
    assert t_summary["vendor_confidence"] == "Confirmed"
    assert "HireVue 3-question STAR timing drill" in t_text
    assert "HireVue" in t_text and "Confirmed" in t_text

    # Unknown SME fallback: generic role-family playbook, no fabricated facts.
    cfg_u = make_runtime_config(tmp_path / "u", make_profile())
    store_u = JobStore(cfg_u.db_path)
    u_id = insert_job(
        store_u,
        key="sme-role",
        title="Data Assistant",
        company="Bluebird Bookkeeping Studio",
        description="Excel and SQL reporting for small business clients.",
    )
    u_path, u_summary = generate_prep_pack(u_id, cfg_u, store_u, stage="interview")
    u_text = u_path.read_text(encoding="utf-8")
    assert u_path.name == "prep_pack_interview.md"
    assert u_summary["playbook_id"] == "unknown_sme"
    assert u_summary["vendor"] is None
    assert u_summary["vendor_source"] == "role_family_playbook"
    assert u_summary["vendor_confidence"] == "Reported"
    assert "No published employer assessment stack found" in u_text
    assert "Panel interview STAR story rehearsal" in u_text
    assert "No curated employer sources captured" in u_text
    assert INTEGRITY_NOTE in u_text

    # Unknown SME with email vendor override still maps drill to vendor.
    ov_path, ov_summary = generate_prep_pack(
        u_id,
        cfg_u,
        store_u,
        stage="oa",
        vendor_override="Criteria Corp",
    )
    ov_text = ov_path.read_text(encoding="utf-8")
    assert ov_summary["vendor"] == "Criteria Corp"
    assert ov_summary["vendor_source"] == "email_override"
    assert "Criteria Corp game-based cognitive drill" in ov_text


# ---------------------------------------------------------------------------
# 3. Ad contact extraction
# ---------------------------------------------------------------------------
def test_extract_ad_contacts_named_contact_apsjobs_uni_and_policies() -> None:
    aps_text = (
        "Agency Contact Officer: Dr Jane Doe\n"
        "For further information about this vacancy, please contact Jane Doe on "
        "(02) 6123 4567 or jane.doe@aps.gov.au.\n"
        "Applications must be submitted online. Apply online only."
    )
    aps = extract_ad_contacts(aps_text)
    assert aps["contact_name"] == "Jane Doe"
    assert aps["contact_first_name"] == "Jane"
    assert aps["contact_email"] == "jane.doe@aps.gov.au"
    assert aps["contact_email_status"] == "published_work"
    assert aps["contact_phone"] and "6123 4567" in aps["contact_phone"]
    assert aps["ad_contact_policy"] == "apply_online_only"
    assert aps["outreach_blocked"] is True
    assert aps["contact_source_quote"]
    assert aps["contact_confidence"] >= 0.7
    assert all(not e["sendable"] for e in aps["emails"])

    uni_text = (
        "Research Assistant (Data Analytics)\n"
        "For enquiries contact Dr Priya Patel at priya.patel@university.edu.au.\n"
        "Send your CV to careers@university.edu.au by 15 January."
    )
    uni = extract_ad_contacts(uni_text)
    assert uni["contact_name"] == "Priya Patel"
    assert uni["contact_first_name"] == "Priya"
    assert uni["contact_email"] == "priya.patel@university.edu.au"
    assert uni["contact_email_status"] == "published_work"
    assert uni["ad_contact_policy"] == "send_application_to_contact"
    assert uni["outreach_blocked"] is False
    emails = {e["email"]: e for e in uni["emails"]}
    assert emails["priya.patel@university.edu.au"]["status"] == "published_work"
    assert emails["priya.patel@university.edu.au"]["sendable"] is True
    assert emails["careers@university.edu.au"]["status"] == "published_role"
    assert emails["careers@university.edu.au"]["sendable"] is True

    do_not = extract_ad_contacts(
        "Please do not contact our team. Email applications to jobs@acme.com."
    )
    assert do_not["do_not_contact"] is True
    assert do_not["ad_contact_policy"] == "do_not_contact"
    assert do_not["outreach_blocked"] is True
    assert all(not e["sendable"] for e in do_not["emails"])
    assert do_not["contact_email"] == "jobs@acme.com"

    no_agencies = extract_ad_contacts(
        "No agencies please. Send applications to careers@acme.com."
    )
    assert no_agencies["no_agencies"] is True
    assert no_agencies["ad_contact_policy"] == "no_agencies"
    assert no_agencies["outreach_blocked"] is True
    assert all(not e["sendable"] for e in no_agencies["emails"])

    generic = extract_ad_contacts("Send your CV to careers@acme.com")
    assert generic["contact_name"] is None
    assert generic["contact_email"] == "careers@acme.com"
    assert generic["contact_email_status"] == "published_role"
    assert generic["contact_role_type"] == "generic"
    assert generic["ad_contact_policy"] == "send_application_to_contact"
    assert generic["emails"][0]["sendable"] is True

    empty = extract_ad_contacts(
        "We are looking for a motivated data analyst with SQL and Excel skills."
    )
    assert empty["contact_name"] is None
    assert empty["contact_email"] is None
    assert empty["ad_contact_policy"] == "unknown"
    assert empty["contact_confidence"] == 0.0
    assert empty["emails"] == []


# ---------------------------------------------------------------------------
# 4. Google X-ray discovery links + strict email sendability gate
# ---------------------------------------------------------------------------
def test_google_xray_links_use_quote_plus_and_no_linkedin_scraping() -> None:
    profile = make_profile()
    job = {
        "id": 99,
        "title": "Data Analyst",
        "company": "Acme",
        "description_md": "SQL and Excel analyst role.",
        "canonical_url": "https://acme.com/careers/99",
    }
    pack = build_contact_discovery_pack(job, profile)
    links = pack["links"]

    expected_alumni = (
        "https://www.google.com/search?q="
        + quote_plus('site:linkedin.com/in "Acme" "University of Sydney"')
    )
    expected_hm = (
        "https://www.google.com/search?q="
        + quote_plus(
            'site:linkedin.com/in "Acme" '
            '("Hiring Manager" OR "Analytics Lead" OR "Data Manager" OR "Team Lead")'
        )
    )
    expected_recruiter = (
        "https://www.google.com/search?q="
        + quote_plus(
            'site:linkedin.com/in "Acme" '
            '("Talent Acquisition" OR "Graduate Recruiter" OR "Recruiter")'
        )
    )
    assert links["xray_alumni"] == expected_alumni
    assert links["xray_hiring_manager"] == expected_hm
    assert links["xray_recruiter"] == expected_recruiter
    assert pack["xray_alumni"] == expected_alumni
    assert pack["xray_hiring_manager"] == expected_hm
    assert pack["xray_recruiter"] == expected_recruiter

    for url in (expected_alumni, expected_hm, expected_recruiter):
        assert " " not in url
        assert "+" in url
        assert "%22Acme%22" in url
        assert "site%3Alinkedin.com%2Fin" in url
        assert "linkedin.com/in/" not in url

    assert links["linkedin_manual_query"] == "Acme University of Sydney"
    assert links["linkedin_url"] == "https://www.linkedin.com/"
    assert links["open_linkedin"] == "https://www.linkedin.com/"
    assert links["linkedin_search_url"] == "https://www.linkedin.com/"
    assert "search/results/people" not in str(links)
    assert "manual-only" in pack["linkedin_policy"].lower()


def test_sendability_gate_published_vs_guessed_and_verified_pattern() -> None:
    profile = make_profile()
    base_job = {
        "id": 1,
        "title": "Analyst",
        "company": "Acme",
        "description_md": (
            "For enquiries contact Jane Doe at jane.doe@acme.com. "
            "Send applications to careers@acme.com."
        ),
        "canonical_url": "https://acme.com/jobs/1",
    }
    pack = build_contact_discovery_pack(base_job, profile)
    by_email = {c["email"]: c for c in pack["contacts"]}
    assert by_email["jane.doe@acme.com"]["status"] == "published_work"
    assert by_email["jane.doe@acme.com"]["sendable"] is True
    assert by_email["jane.doe@acme.com"]["source_quote"]
    assert by_email["jane.doe@acme.com"]["source_url"] == "https://acme.com/jobs/1"
    assert by_email["careers@acme.com"]["status"] == "published_role"
    assert by_email["careers@acme.com"]["sendable"] is True
    assert len(pack["sendable_emails"]) == 2
    assert SENDABLE_STATUSES == {"published_role", "published_work"}

    # Guessed / verified_pattern addresses are NEVER sendable.
    for status in ("guessed", "verified_pattern"):
        job = dict(base_job)
        job["description_md"] = ""
        job["contact_email"] = "john.smith@acme.com"
        job["contact_email_status"] = status
        job["contact_source_quote"] = "press release"
        job["contact_email_source_url"] = "https://acme.com/team"
        g_pack = build_contact_discovery_pack(job, profile)
        g_entry = next(c for c in g_pack["contacts"] if c["email"] == "john.smith@acme.com")
        assert g_entry["status"] == status
        assert g_entry["sendable"] is False
        assert status in g_entry["sendable_reason"]
        assert g_pack["sendable_emails"] == []

    # published_work needs a source quote or URL to be sendable.
    no_source = {
        "id": 2,
        "title": "Analyst",
        "company": "Acme",
        "description_md": "",
        "contact_email": "jane.doe@acme.com",
        "contact_email_status": "published_work",
    }
    ns_pack = build_contact_discovery_pack(no_source, profile)
    ns_entry = next(c for c in ns_pack["contacts"] if c["email"] == "jane.doe@acme.com")
    assert ns_entry["sendable"] is False
    assert ns_entry["sendable_reason"] == "missing_source_quote_or_url"

    with_source = dict(no_source)
    with_source["contact_source_quote"] = "Jane Doe - jane.doe@acme.com - Analytics Lead"
    with_source["contact_email_source_url"] = "https://acme.com/team/jane-doe"
    ws_pack = build_contact_discovery_pack(with_source, profile)
    ws_entry = next(c for c in ws_pack["contacts"] if c["email"] == "jane.doe@acme.com")
    assert ws_entry["sendable"] is True
    assert ws_entry["source_url"] == "https://acme.com/team/jane-doe"

    # Blocking ad policies force all emails non-sendable.
    blocked_job = dict(base_job)
    blocked_job["description_md"] = (
        "For enquiries contact Jane Doe at jane.doe@acme.com. Apply online only."
    )
    b_pack = build_contact_discovery_pack(blocked_job, profile)
    assert b_pack["outreach_blocked"] is True
    assert all(not c["sendable"] for c in b_pack["contacts"])
    assert b_pack["sendable_emails"] == []


# ---------------------------------------------------------------------------
# 5. Spam Act s 17/s 18 compliant outreach drafts
# ---------------------------------------------------------------------------
def test_compliant_outreach_draft_spam_act_s17_s18_and_word_counts() -> None:
    profile = make_profile()
    job = {
        "id": 42,
        "title": "Data Analyst",
        "company": "Acme Retail",
        "description_md": (
            "Junior Data Analyst using SQL, Excel and Power BI. "
            "For enquiries contact Jane Doe at jane.doe@acme.com."
        ),
    }
    touch1 = build_compliant_outreach_draft(
        job,
        profile,
        proof_project_summary="Built a retail pricing dashboard cutting reporting time by 35%",
    )
    assert 75 <= touch1["word_count"] <= 110
    assert touch1["word_count"] == len(touch1["body_without_signature"].split())
    assert touch1["total_word_count"] == len(touch1["body"].split())
    assert touch1["total_word_count"] <= 110
    body = touch1["body"]
    assert "applied for the Data Analyst role" in body
    assert "Acme Retail" in body
    assert "Job ID 42" in body
    assert "Built a retail pricing dashboard cutting reporting time by 35%" in body
    assert "https://github.com/janedoe/retail-pricing-analytics" in body
    assert "Hi Jane," in body
    assert profile.name in body
    assert profile.email in body
    assert profile.phone in body
    assert OPT_OUT_LINE in body
    assert "no thanks" in body
    assert "unsubscribe" not in touch1["subject"].lower()
    assert not touch1["subject"].lower().startswith("re:")
    assert "\u2014" not in body
    assert touch1["opt_out_line"] == OPT_OUT_LINE
    assert touch1["compliance"]["s17_sender_identified"] is True
    assert touch1["compliance"]["s18_opt_out_included"] is True
    assert touch1["compliance"]["max_touches"] == MAX_TOUCHES == 2
    assert touch1["compliance"]["requires_human_send"] is True
    assert touch1["sender_identification"]["name"] == profile.name
    assert touch1["sender_identification"]["email"] == profile.email
    assert touch1["sender_identification"]["phone"] == profile.phone

    touch2 = build_compliant_outreach_draft(job, profile, touch=2)
    assert 30 <= touch2["word_count"] <= 60
    assert touch2["word_count"] == len(touch2["body_without_signature"].split())
    assert touch2["same_thread"] is True
    assert touch2["in_reply_to_touch"] == 1
    assert touch2["max_touches"] == 2
    assert touch2["subject"] == touch1["subject"]
    assert "follow-up" in touch2["body"].lower()
    assert "no thanks" in touch2["body"].lower() and "unsubscribe" in touch2["body"].lower()
    assert profile.name in touch2["body"] and profile.email in touch2["body"]
    assert touch2["compliance"]["s17_sender_identified"] is True
    assert touch2["compliance"]["s18_opt_out_included"] is True
    assert touch2["due_after_business_days"] == 5
    assert touch2["window_business_days"] == [5, 7]

    # Hard cap: no touch 3.
    with pytest.raises(ValueError, match="max 2"):
        build_compliant_outreach_draft(job, profile, touch=3)


# ---------------------------------------------------------------------------
# 6. Outreach send/follow-up gate: 2 touches, 5 business days, suppression
# ---------------------------------------------------------------------------
def test_outreach_gate_max_two_touches_five_business_days_and_suppression(
    tmp_path: Path,
) -> None:
    profile = make_profile()
    cfg = make_runtime_config(tmp_path, profile)
    store = JobStore(cfg.db_path)
    job_id = insert_job(
        store,
        key="outreach-gate",
        title="Data Analyst",
        company="Acme Retail",
        description=JOB_DESCRIPTION,
    )

    allowed, reason = is_outreach_allowed(job_id, store)
    assert allowed is True
    assert "first_touch" in reason

    outreach_id = store.create_outreach(
        job_id=job_id,
        body="Hi Jane, initial note with opt-out.",
        subject="Application: Data Analyst at Acme Retail - Jane Doe",
        channel="email",
        recipient_role="hiring_manager",
        recipient_name="Jane Doe",
        recipient_contact="jane.doe@acme.com",
        idempotency_key="outreach:gate:1",
    )
    now = datetime.now(timezone.utc)

    # Sent 2 business days ago -> follow-up too early.
    two_days_ago = (_subtract_business_days(now, 2) - timedelta(minutes=1)).isoformat()
    with store.write_tx() as conn:
        conn.execute(
            "UPDATE outreach SET status='sent', sent_at=?, updated_at=? WHERE id=?",
            (two_days_ago, two_days_ago, outreach_id),
        )
    allowed, reason = is_outreach_allowed(job_id, store)
    assert allowed is False
    assert "follow_up_too_early" in reason

    # Sent 5 business days ago -> follow-up allowed (inside 5-7 day window).
    five_days_ago = (_subtract_business_days(now, 5) - timedelta(minutes=1)).isoformat()
    with store.write_tx() as conn:
        conn.execute(
            "UPDATE outreach SET sent_at=?, updated_at=? WHERE id=?",
            (five_days_ago, five_days_ago, outreach_id),
        )
    allowed, reason = is_outreach_allowed(job_id, store)
    assert allowed is True
    assert "follow_up_allowed" in reason
    assert "5-7 business day" in reason

    # Sent 8 business days ago -> window expired (7 business days max).
    eight_days_ago = (_subtract_business_days(now, 8) - timedelta(minutes=1)).isoformat()
    with store.write_tx() as conn:
        conn.execute(
            "UPDATE outreach SET sent_at=?, updated_at=? WHERE id=?",
            (eight_days_ago, eight_days_ago, outreach_id),
        )
    allowed, reason = is_outreach_allowed(job_id, store)
    assert allowed is False
    assert "follow_up_window_expired" in reason

    # Second touch sent -> hard cap blocks any further contact.
    with store.write_tx() as conn:
        conn.execute(
            "UPDATE outreach SET sent_at=?, followup_sent_at=?, status='sent', updated_at=? WHERE id=?",
            (five_days_ago, now.isoformat(), now.isoformat(), outreach_id),
        )
    allowed, reason = is_outreach_allowed(job_id, store)
    assert allowed is False
    assert "max_touches_reached" in reason

    # Reply / opt-out status stops the sequence immediately.
    with store.write_tx() as conn:
        conn.execute(
            "UPDATE outreach SET status='replied', followup_sent_at=NULL WHERE id=?",
            (outreach_id,),
        )
    allowed, reason = is_outreach_allowed(job_id, store)
    assert allowed is False
    assert "reply" in reason.lower() or "stop" in reason.lower()

    # Suppression event stops sequence too.
    job2 = insert_job(
        store,
        key="outreach-event",
        title="Analyst",
        company="Event Co",
        description="SQL analyst role.",
    )
    oid2 = store.create_outreach(
        job_id=job2,
        body="Hi team",
        recipient_contact="hr@eventco.test",
        idempotency_key="outreach:event:1",
    )
    with store.write_tx() as conn:
        conn.execute(
            "UPDATE outreach SET status='sent', sent_at=?, updated_at=? WHERE id=?",
            (five_days_ago, five_days_ago, oid2),
        )
    assert is_outreach_allowed(job2, store)[0] is True
    store.log_event("outreach.opted_out", job_id=job2, payload={"reason": "no thanks"})
    allowed, reason = is_outreach_allowed(job2, store)
    assert allowed is False
    assert "suppressed" in reason.lower() or "opted" in reason.lower()

    # record_outreach_opt_out + kv_state suppression stops another job.
    job3 = insert_job(
        store,
        key="outreach-optout",
        title="Analyst",
        company="OptOut Co",
        description="SQL analyst role.",
    )
    oid3 = store.create_outreach(
        job_id=job3,
        body="Hi Jane",
        recipient_contact="jane@optout.test",
        idempotency_key="outreach:optout:1",
    )
    with store.write_tx() as conn:
        conn.execute(
            "UPDATE outreach SET status='sent', sent_at=?, updated_at=? WHERE id=?",
            (five_days_ago, five_days_ago, oid3),
        )
    assert is_outreach_allowed(job3, store)[0] is True
    record_outreach_opt_out(store, job3, email="jane@optout.test", reason="asked not to write")
    allowed, reason = is_outreach_allowed(job3, store)
    assert allowed is False
    assert "suppress" in reason.lower() or "opted" in reason.lower()


# ---------------------------------------------------------------------------
# 7. Pipeline wiring: outreach row + approval notification enrichment
# ---------------------------------------------------------------------------
def test_pipeline_enriches_outreach_and_outbox_with_contact_footer_and_xray(
    tmp_path: Path,
) -> None:
    profile = make_profile()
    cfg = make_runtime_config(tmp_path, profile)
    store = JobStore(cfg.db_path)
    description = (
        JOB_DESCRIPTION
        + " For enquiries contact Jane Doe at jane.doe@acme.com or call +61 400 555 123."
    )
    job_id = insert_job(
        store,
        key="pipeline-outreach",
        title="Junior Data Analyst",
        company="Acme Retail",
        description=description,
    )

    result = render_and_qa_job(job_id, cfg, store, generate_docx=False)
    assert result["qa_passed"] is True, result["errors"]
    assert result["ad_contact"]["contact_name"] == "Jane Doe"
    assert result["ad_contact"]["contact_email"] == "jane.doe@acme.com"
    assert result["ad_contact"]["ad_contact_policy"] == "contact_for_questions"
    assert result["contact_discovery"]["sendable_emails"]
    assert "xray_alumni" in result["contact_discovery"]["links"]

    assert result["outreach_id"] is not None
    with store.read_conn() as conn:
        outreach_row = dict(
            conn.execute(
                "SELECT * FROM outreach WHERE id = ?", (result["outreach_id"],)
            ).fetchone()
        )
    assert outreach_row["recipient_name"] == "Jane Doe"
    assert outreach_row["recipient_contact"] == "jane.doe@acme.com"
    assert outreach_row["recipient_role"] in {"named_in_ad", "hiring_manager"}
    assert OPT_OUT_LINE in outreach_row["body"]
    assert profile.name in outreach_row["body"]
    assert profile.email in outreach_row["body"]
    assert profile.phone in outreach_row["body"]
    assert len(outreach_row["body"].split()) >= 75

    unsent = store.fetch_unsent_outbox(limit=10)
    assert len(unsent) == 1
    outbox_body = unsent[0]["body"]
    assert "Ad contact: Jane Doe" in outbox_body
    assert "jane.doe@acme.com" in outbox_body
    assert "published_work" in outbox_body
    assert "contact_for_questions" in outbox_body
    links = result["contact_discovery"]["links"]
    assert links["xray_alumni"] in outbox_body
    assert links["xray_hiring_manager"] in outbox_body
    assert links["xray_recruiter"] in outbox_body
    assert "https://www.linkedin.com/" in outbox_body
    assert "Reply approve to proceed" in outbox_body

    # Persisted event payload carries ad contact + discovery links.
    with store.read_conn() as conn:
        row = conn.execute(
            "SELECT payload_json FROM events WHERE job_id = ? AND event_type = 'tailor.completed'",
            (job_id,),
        ).fetchone()
    assert row is not None
    assert "Jane Doe" in row["payload_json"]
    assert "xray_alumni" in row["payload_json"]

    # Idempotent rerun does not duplicate outreach or outbox rows.
    result2 = render_and_qa_job(job_id, cfg, store, generate_docx=False)
    assert result2["qa_passed"] is True
    assert result2["outreach_id"] == result["outreach_id"]
    with store.read_conn() as conn:
        outreach_count = conn.execute(
            "SELECT COUNT(*) AS c FROM outreach WHERE job_id = ?", (job_id,)
        ).fetchone()["c"]
    assert outreach_count == 1
    assert len(store.fetch_unsent_outbox(limit=10)) == 1


# ---------------------------------------------------------------------------
# 8. Phase 2 review regressions: outreach compliance, gating, follow-up sweep
# ---------------------------------------------------------------------------


def test_contact_sendability_rejects_generic_nonrecruiting_and_requires_evidence() -> None:
    profile = make_profile()
    generic_addresses = (
        "privacy@acme.com",
        "newsletter@acme.com",
        "noreply@acme.com",
        "legal@acme.com",
        "support@acme.com",
        "billing@acme.com",
    )
    for addr in generic_addresses:
        extracted = extract_ad_contacts(f"For more information contact {addr}.")
        entries = [e for e in extracted["emails"] if e["email"] == addr]
        assert entries, addr
        assert entries[0]["status"] == "unknown", addr
        assert entries[0]["sendable"] is False, addr

    for prefix in ("careers", "jobs", "talent", "hr", "hiring", "recruiting"):
        addr = f"{prefix}@acme.com"
        extracted = extract_ad_contacts(f"Send your CV to {addr}.")
        entries = [e for e in extracted["emails"] if e["email"] == addr]
        assert entries and entries[0]["status"] == "published_role", addr
        assert entries[0]["sendable"] is True, addr

    named = extract_ad_contacts("For enquiries contact Jane Doe at jane.doe@acme.com.")
    named_email = next(e for e in named["emails"] if e["email"] == "jane.doe@acme.com")
    assert named_email["status"] == "published_work"
    assert named_email["sendable"] is True

    unmatched = extract_ad_contacts("Reach jane.doe@acme.com for details.")
    unmatched_email = next(
        e for e in unmatched["emails"] if e["email"] == "jane.doe@acme.com"
    )
    assert unmatched_email["status"] == "unknown"
    assert unmatched_email["sendable"] is False

    # Explicit job field must NOT inherit job_url or another contact's quote.
    job = {
        "id": 7,
        "title": "Analyst",
        "company": "Acme",
        "description_md": "For enquiries contact John Smith at john.smith@acme.com.",
        "canonical_url": "https://acme.com/jobs/7",
        "contact_email": "jane.doe@acme.com",
        "contact_email_status": "published_work",
    }
    pack = build_contact_discovery_pack(job, profile)
    explicit = next(c for c in pack["contacts"] if c["email"] == "jane.doe@acme.com")
    assert explicit["sendable"] is False
    assert explicit["source_url"] == ""

    privacy_job = {
        "id": 8,
        "title": "Analyst",
        "company": "Acme",
        "description_md": "Data analyst role.",
        "canonical_url": "https://acme.com/jobs/8",
        "contact_email": "privacy@acme.com",
        "contact_email_status": "published_role",
    }
    privacy_pack = build_contact_discovery_pack(privacy_job, profile)
    assert privacy_pack["sendable"] is False
    privacy_contact = privacy_pack["contacts"][0]
    assert privacy_contact["status"] == "unknown"
    assert privacy_contact["sendable"] is False

    owned_evidence_job = dict(job)
    owned_evidence_job.pop("contact_email_status", None)
    owned_evidence_job["contact_email"] = "jane.doe@acme.com"
    owned_evidence_job["contact_email_status"] = "published_work"
    owned_evidence_job["contact_source_quote"] = "Jane Doe at jane.doe@acme.com"
    owned_evidence_job.pop("canonical_url", None)
    owned_pack = build_contact_discovery_pack(owned_evidence_job, profile)
    owned = next(c for c in owned_pack["contacts"] if c["email"] == "jane.doe@acme.com")
    assert owned["sendable"] is True


def test_pipeline_blocked_and_nonsendable_contacts_persist_no_outreach_recipient(
    tmp_path: Path,
) -> None:
    profile = make_profile()
    cfg = make_runtime_config(tmp_path, profile)
    store = JobStore(cfg.db_path)

    blocked_job = insert_job(
        store,
        key="pipeline-blocked-outreach",
        title="Junior Data Analyst",
        company="Acme Retail",
        description=(
            JOB_DESCRIPTION
            + " For enquiries contact Jane Doe at jane.doe@acme.com. Apply online only."
        ),
    )
    blocked_result = render_and_qa_job(
        blocked_job, cfg, store, generate_docx=False
    )
    assert blocked_result["qa_passed"] is True, blocked_result["errors"]
    assert blocked_result["outreach_id"] is None
    with store.read_conn() as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) AS c FROM outreach WHERE job_id = ?", (blocked_job,)
            ).fetchone()["c"]
            == 0
        )
        payload_row = conn.execute(
            "SELECT payload_json FROM events WHERE job_id = ? AND event_type = 'tailor.completed'",
            (blocked_job,),
        ).fetchone()
    assert "jane.doe@acme.com" not in payload_row["payload_json"]
    blocked_outbox = next(
        row for row in store.fetch_unsent_outbox(limit=10) if row["job_id"] == blocked_job
    )
    assert "Outreach blocked by ad policy" in blocked_outbox["body"]
    assert "apply_online_only" in blocked_outbox["body"]
    assert "jane.doe@acme.com" not in blocked_outbox["body"]
    assert "Hiring-manager outreach draft saved" not in blocked_outbox["body"]

    nonsendable_job = insert_job(
        store,
        key="pipeline-nonsendable-contact",
        title="Junior Data Analyst",
        company="Acme Retail",
        description=(
            JOB_DESCRIPTION
            + " For privacy requests contact privacy@acme.com by post."
        ),
    )
    nonsendable_result = render_and_qa_job(
        nonsendable_job, cfg, store, generate_docx=False
    )
    assert nonsendable_result["qa_passed"] is True, nonsendable_result["errors"]
    assert nonsendable_result["outreach_id"] is None
    with store.read_conn() as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) AS c FROM outreach WHERE job_id = ?",
                (nonsendable_job,),
            ).fetchone()["c"]
            == 0
        )
        payload_row2 = conn.execute(
            "SELECT payload_json FROM events WHERE job_id = ? AND event_type = 'tailor.completed'",
            (nonsendable_job,),
        ).fetchone()
    assert "privacy@acme.com" not in payload_row2["payload_json"]
    nonsendable_outbox = next(
        row
        for row in store.fetch_unsent_outbox(limit=10)
        if row["job_id"] == nonsendable_job
    )
    assert "privacy@acme.com" not in nonsendable_outbox["body"]


def test_outreach_gate_checks_ad_policy_and_non_sendable_contacts(
    tmp_path: Path,
) -> None:
    profile = make_profile()
    cfg = make_runtime_config(tmp_path, profile)
    store = JobStore(cfg.db_path)

    cases = [
        (
            "do-not-contact",
            "Please do not contact our team. Send applications to jobs@acme.com.",
            "blocked_ad_policy",
        ),
        (
            "apply-online",
            "Apply online only. Send your CV to careers@acme.com.",
            "blocked_ad_policy",
        ),
        (
            "no-agencies",
            "No agencies please. Send your CV to careers@acme.com.",
            "blocked_ad_policy",
        ),
        (
            "privacy-contact",
            "For questions contact privacy@acme.com.",
            "blocked_ad_policy",
        ),
    ]
    for key, description, expected_reason in cases:
        job_id = insert_job(
            store,
            key=key,
            title="Data Analyst",
            company="Acme",
            description=description,
        )
        allowed, reason = is_outreach_allowed(job_id, store)
        assert allowed is False, (key, reason)
        assert reason.startswith(expected_reason), (key, reason)

    # Added policy phrase coverage.
    for phrase in (
        "Do not send applications by email.",
        "No emailed applications.",
        "Apply online.",
        "Apply via the portal.",
    ):
        extracted = extract_ad_contacts(phrase)
        assert extracted["ad_contact_policy"] == "apply_online_only", phrase
        assert extracted["outreach_blocked"] is True, phrase


def test_outreach_opt_out_merges_and_respects_job_email_domain_scoping(
    tmp_path: Path,
) -> None:
    profile = make_profile()
    cfg = make_runtime_config(tmp_path, profile)
    store = JobStore(cfg.db_path)

    # Preserve pre-existing domain scoping during merge too.
    store.set_kv(
        "outreach_suppression",
        {
            "job_ids": [999],
            "emails": ["old@old.test"],
            "domains": ["keep-domain.test"],
            "reason": "legacy",
        },
    )
    job_a = insert_job(
        store,
        key="optout-a",
        title="Data Analyst",
        company="A",
        description="SQL analyst role.",
    )
    job_b = insert_job(
        store,
        key="optout-b",
        title="Data Analyst",
        company="B",
        description="SQL analyst role.",
    )
    job_c = insert_job(
        store,
        key="optout-c",
        title="Data Analyst",
        company="C",
        description="SQL analyst role.",
    )
    job_d = insert_job(
        store,
        key="optout-d",
        title="Data Analyst",
        company="D",
        description="SQL analyst role.",
    )

    record_outreach_opt_out(store, job_a, email="a@x.test", reason="asked not to write")
    record_outreach_opt_out(store, job_b, email="b@y.test", reason="unsubscribe")

    merged = store.get_kv("outreach_suppression")
    assert set(merged["job_ids"]) == {999, job_a, job_b}
    assert set(merged["emails"]) == {"old@old.test", "a@x.test", "b@y.test"}
    assert merged["domains"] == ["keep-domain.test"]
    suppressed_emails = store.get_kv("outreach_suppressed_emails")
    assert set(suppressed_emails) == {"a@x.test", "b@y.test"}

    recent_sent = (
        _subtract_business_days(datetime.now(timezone.utc), 5) - timedelta(minutes=1)
    ).isoformat()
    for job_id, contact in (
        (job_a, "a@x.test"),
        (job_b, "b@y.test"),
        (job_c, "c@z.test"),
        (job_d, "d@x.test"),
    ):
        oid = store.create_outreach(
            job_id=job_id,
            body="Hi",
            recipient_contact=contact,
            idempotency_key=f"optout-scope:{job_id}",
        )
        with store.write_tx() as conn:
            conn.execute(
                "UPDATE outreach SET status='sent', sent_at=? WHERE id=?",
                (recent_sent, oid),
            )

    assert is_outreach_allowed(job_a, store)[0] is False
    assert is_outreach_allowed(job_b, store)[0] is False
    # Unrelated job and same-domain-different-email job are NOT suppressed.
    assert is_outreach_allowed(job_c, store)[0] is True
    assert is_outreach_allowed(job_d, store)[0] is True


def test_draft_compliance_is_derived_from_body_and_refuses_blocked_or_incomplete(
    tmp_path: Path,
) -> None:
    job = {
        "id": 42,
        "title": "Data Analyst",
        "company": "Acme Retail",
        "description_md": (
            "Junior Data Analyst using SQL and Excel. "
            "For enquiries contact Jane Doe at jane.doe@acme.com."
        ),
    }
    good_profile = make_profile()
    good = build_compliant_outreach_draft(job, good_profile, touch=1)
    assert good["sendable"] is True
    assert good["compliance"]["sendable"] is True
    assert good["compliance"]["s17_sender_identified"] is True
    assert good["compliance"]["s18_opt_out_included"] is True

    no_phone_profile = make_profile(phone="")
    no_phone = build_compliant_outreach_draft(job, no_phone_profile, touch=1)
    assert no_phone["compliance"]["s17_sender_identified"] is False
    assert no_phone["sendable"] is False
    assert no_phone["compliance"]["sendable"] is False
    assert "s17" in no_phone["sendable_reason"]

    placeholder_profile = make_profile(name="Candidate", email="example@example.com")
    placeholder = build_compliant_outreach_draft(job, placeholder_profile, touch=1)
    assert placeholder["compliance"]["s17_sender_identified"] is False
    assert placeholder["sendable"] is False

    blocked_job = dict(job)
    blocked_job["description_md"] = (
        "Junior Data Analyst using SQL and Excel. "
        "For enquiries contact Jane Doe at jane.doe@acme.com. Apply online only."
    )
    blocked = build_compliant_outreach_draft(blocked_job, good_profile, touch=1)
    assert blocked["outreach_blocked"] is True
    assert blocked["sendable"] is False
    assert blocked["compliance"]["sendable"] is False
    assert blocked["sendable_reason"].startswith("blocked_ad_policy")
    touch2_blocked = build_compliant_outreach_draft(
        blocked_job, good_profile, touch=2
    )
    assert touch2_blocked["sendable"] is False


def test_prep_pack_sanitizes_html_newlines_and_javascript_links(
    tmp_path: Path,
) -> None:
    profile = make_profile()
    profile.projects[0].url = "javascript:alert(1)"
    cfg = make_runtime_config(tmp_path, profile)
    store = JobStore(cfg.db_path)
    job_id = insert_job(
        store,
        key="prep-injection",
        title=(
            "Analyst\nrole: injected <img src=x onerror=alert(1)> "
            "[click](javascript:alert(1))"
        ),
        company="Evil Co\n---\n<img src=x onerror=alert(1)>",
        description=(
            JOB_DESCRIPTION
            + " SQL <script>alert(1)</script> <img src=x onerror=alert(1)>"
        ),
    )
    store.insert_evaluation(
        job_id=job_id,
        tier="tier1",
        rubric_version=cfg.rubric_version,
        profile_version=cfg.profile_version,
        policy_version=cfg.policy_version,
        model="test",
        input_hash="hash",
        scores={
            "honest_gaps": [
                "<img src=x onerror=alert(1)>",
                "[gap](javascript:alert(1))",
                "evidence\n---\ninjected: true",
            ]
        },
        fit_score=80,
        worth_it_score=80,
        scam_risk=0,
        ghost_risk=0,
        legitimacy_tier="likely_legit",
        verdict="shortlist",
    )

    path, summary = generate_prep_pack(
        job_id,
        cfg,
        store,
        stage="oa",
        vendor_override="Evil\nvendor_source: hacked <img src=x onerror=alert(1)>",
    )
    text = path.read_text(encoding="utf-8")
    assert "<img" not in text
    assert "onerror" not in text
    assert "<script" not in text
    assert "javascript:" not in text.lower()
    assert "\ninjected: true" not in text
    assert "\nrole: injected" not in text
    assert "\nvendor_source: hacked" not in text

    lines = text.splitlines()
    fm_end = lines.index("---", 1)
    front_matter = "\n".join(lines[1:fm_end])
    parsed = yaml.safe_load(front_matter)
    assert isinstance(parsed, dict)
    assert "injected" not in parsed
    assert parsed["company"].startswith("Evil Co")
    assert "\n" not in parsed["company"]
    assert "<img" not in parsed["role"]
    assert "<img" not in parsed["vendor"]
    assert "javascript:" not in parsed["role"].lower()
    assert "Evil" in summary["vendor"]


def test_chromium_pointer_read_is_streamed_and_invalid_target_is_not_returned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jobsearch.tailor import renderer_chromium

    binary = tmp_path / "fake-chromium"
    binary.write_bytes(b"\x7fELF" + b"\x00" * 64)
    binary.chmod(0o755)

    # Ensure resolution never calls Path.read_bytes (which would load a huge binary).
    def _forbid_read_bytes(self):
        raise AssertionError("read_bytes must not be used to probe executables")

    monkeypatch.setattr(Path, "read_bytes", _forbid_read_bytes)
    assert renderer_chromium._resolve_configured_executable(str(binary)) == str(binary)

    # Even an executable pointer file with an invalid target must not be returned.
    bad_pointer = tmp_path / "bad-pointer"
    bad_pointer.write_text("/no/such/chromium\n", encoding="utf-8")
    bad_pointer.chmod(0o755)
    assert renderer_chromium._resolve_configured_executable(str(bad_pointer)) is None

    good_pointer = tmp_path / "good-pointer"
    good_pointer.write_text(str(binary) + "\n", encoding="utf-8")
    assert renderer_chromium._resolve_configured_executable(str(good_pointer)) == str(
        binary
    )

    empty_pointer = tmp_path / "empty-pointer"
    empty_pointer.write_bytes(b"")
    empty_pointer.chmod(0o755)
    assert renderer_chromium._resolve_configured_executable(str(empty_pointer)) is None


def test_emit_due_outreach_followups_emits_one_compliant_touch2_reminder(
    tmp_path: Path,
) -> None:
    profile = make_profile()
    cfg = make_runtime_config(tmp_path, profile)
    store = JobStore(cfg.db_path)
    job_id = insert_job(
        store,
        key="followup-due",
        title="Data Analyst",
        company="Acme Retail",
        description=(
            JOB_DESCRIPTION
            + " For enquiries contact Jane Doe at jane.doe@acme.com."
        ),
    )
    now = datetime(2026, 3, 11, 10, 0, tzinfo=timezone.utc)
    outreach_id = store.create_outreach(
        job_id=job_id,
        body="Hi Jane, initial note with opt-out.",
        subject="Application: Data Analyst at Acme Retail - Jane Doe",
        channel="email",
        recipient_role="hiring_manager",
        recipient_name="Jane Doe",
        recipient_contact="jane.doe@acme.com",
        idempotency_key="followup-due:1",
    )
    five_days_ago = (_subtract_business_days(now, 5) - timedelta(minutes=1)).isoformat()
    with store.write_tx() as conn:
        conn.execute(
            "UPDATE outreach SET status='sent', sent_at=?, updated_at=? WHERE id=?",
            (five_days_ago, five_days_ago, outreach_id),
        )

    result = emit_due_outreach_followups(cfg, store, now=now)
    assert result["scanned"] == 1
    assert result["emitted"] == 1
    assert result["reminders_emitted"] == 1
    assert result["closed_no_response"] == 0
    followup = result["followups"][0]
    draft = followup["draft"]
    assert 30 <= draft["body_word_count"] <= 60
    assert draft["touch"] == 2
    assert draft["same_thread"] is True
    assert draft["sendable"] is True
    assert draft["compliance"]["s17_sender_identified"] is True
    assert draft["compliance"]["s18_opt_out_included"] is True

    unsent = store.fetch_unsent_outbox(limit=10)
    assert len(unsent) == 1
    outbox_body = unsent[0]["body"]
    assert draft["body"] in outbox_body
    assert "follow-up" in outbox_body.lower()
    assert "no thanks" in outbox_body.lower()
    assert "unsubscribe" in outbox_body.lower()

    # Idempotent rerun emits no duplicate reminder.
    again = emit_due_outreach_followups(cfg, store, now=now)
    assert again["emitted"] == 0
    assert len(store.fetch_unsent_outbox(limit=10)) == 1


def test_emit_due_outreach_followups_closes_stale_and_skips_blocked(
    tmp_path: Path,
) -> None:
    profile = make_profile()
    cfg = make_runtime_config(tmp_path, profile)
    store = JobStore(cfg.db_path)
    now = datetime(2026, 3, 11, 10, 0, tzinfo=timezone.utc)

    # Stale >7 business days -> closed_no_response.
    stale_job = insert_job(
        store,
        key="followup-stale",
        title="Data Analyst",
        company="Acme Retail",
        description=(
            JOB_DESCRIPTION
            + " For enquiries contact Jane Doe at jane.doe@acme.com."
        ),
    )
    stale_id = store.create_outreach(
        job_id=stale_job,
        body="Initial",
        recipient_contact="jane.doe@acme.com",
        idempotency_key="followup-stale:1",
    )
    eight_days_ago = (_subtract_business_days(now, 8) - timedelta(minutes=1)).isoformat()
    with store.write_tx() as conn:
        conn.execute(
            "UPDATE outreach SET status='sent', sent_at=?, updated_at=? WHERE id=?",
            (eight_days_ago, eight_days_ago, stale_id),
        )

    stale_result = emit_due_outreach_followups(cfg, store, now=now)
    assert stale_result["closed_no_response"] == 1
    assert stale_result["emitted"] == 0
    with store.read_conn() as conn:
        status = conn.execute(
            "SELECT status FROM outreach WHERE id = ?", (stale_id,)
        ).fetchone()["status"]
    assert status == "closed_no_response"
    assert store.fetch_unsent_outbox(limit=10) == []

    # Blocked ad policy -> no follow-up reminder, row remains open.
    blocked_job = insert_job(
        store,
        key="followup-blocked",
        title="Data Analyst",
        company="Blocked Co",
        description=(
            JOB_DESCRIPTION
            + " For enquiries contact Jane Doe at jane.doe@acme.com. Apply online only."
        ),
    )
    blocked_id = store.create_outreach(
        job_id=blocked_job,
        body="Initial",
        recipient_contact="jane.doe@acme.com",
        idempotency_key="followup-blocked:1",
    )
    five_days_ago = (_subtract_business_days(now, 5) - timedelta(minutes=1)).isoformat()
    with store.write_tx() as conn:
        conn.execute(
            "UPDATE outreach SET status='sent', sent_at=?, updated_at=? WHERE id=?",
            (five_days_ago, five_days_ago, blocked_id),
        )

    blocked_result = emit_due_outreach_followups(cfg, store, now=now)
    assert blocked_result["emitted"] == 0
    assert any(
        item["reason"].startswith("blocked_ad_policy")
        for item in blocked_result["skipped_items"]
    )
    with store.read_conn() as conn:
        blocked_status = conn.execute(
            "SELECT status FROM outreach WHERE id = ?", (blocked_id,)
        ).fetchone()["status"]
    assert blocked_status == "sent"
    assert store.fetch_unsent_outbox(limit=10) == []

    # Too early (3 business days) -> skipped, not closed.
    early_job = insert_job(
        store,
        key="followup-early",
        title="Data Analyst",
        company="Early Co",
        description=(
            JOB_DESCRIPTION
            + " For enquiries contact Jane Doe at jane.doe@acme.com."
        ),
    )
    early_id = store.create_outreach(
        job_id=early_job,
        body="Initial",
        recipient_contact="jane.doe@acme.com",
        idempotency_key="followup-early:1",
    )
    three_days_ago = (_subtract_business_days(now, 3) - timedelta(minutes=1)).isoformat()
    with store.write_tx() as conn:
        conn.execute(
            "UPDATE outreach SET status='sent', sent_at=?, updated_at=? WHERE id=?",
            (three_days_ago, three_days_ago, early_id),
        )
    early_result = emit_due_outreach_followups(cfg, store, now=now)
    assert early_result["emitted"] == 0
    assert early_result["closed_no_response"] == 0
    assert any(
        "follow_up_too_early" in item["reason"]
        for item in early_result["skipped_items"]
    )
