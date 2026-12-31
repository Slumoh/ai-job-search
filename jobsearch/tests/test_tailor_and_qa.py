"""Thorough tests for evidence-locked tailoring, rendering, QA, and CV import."""

from __future__ import annotations

import html as html_lib
from pathlib import Path
from typing import Any

import pytest
import yaml
from docx import Document
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from jobsearch.config import RuntimeConfig, load_runtime_config, load_yaml
from jobsearch.db.store import JobStore
from jobsearch.models import (
    CandidateEducation,
    CandidateExperience,
    CandidateProfile,
    CandidateProject,
    EvidenceItem,
    ScreeningAnswerBank,
    TailoringPlan,
)
from jobsearch.tailor import renderer_chromium
from jobsearch.tailor.claims import verify_tailoring_plan
from jobsearch.tailor.compose import (
    build_deterministic_tailoring_plan,
    extract_jd_keywords,
    render_html_documents,
)
from jobsearch.tailor.pipeline import render_and_qa_job
from jobsearch.tailor.profile import (
    import_cv_file_to_profile,
    import_cv_text_to_profile,
    validate_profile,
)
from jobsearch.tailor.qa import run_document_qa
from jobsearch.tailor.renderer_chromium import find_chromium_executable, render_html_to_pdf
from jobsearch.tailor.renderer_docx import render_cover_docx, render_cv_docx

REPO_ROOT = Path(__file__).resolve().parents[1]
RUBRIC = load_yaml(REPO_ROOT / "config" / "rubric.yaml")

JOB_DESCRIPTION = (
    "We are seeking a Junior Data Analyst to support pricing and commercial reporting. "
    "You will use SQL, Python, Excel and Power BI to clean operational data, build dashboards, "
    "analyse price elasticity, and maintain CRM data quality. Econometrics and market research "
    "skills are a plus."
)


# ---------------------------------------------------------------------------
# Fixtures and helpers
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
            ),
            "remote_data_ops_bi": (
                "Commerce (Economics & Data Analytics) undergraduate skilled in structured data "
                "operations, CRM data hygiene, SQL reporting, and clear executive dashboards."
            ),
            "remote_data_entry": (
                "Detail-oriented Commerce (Economics & Data Analytics) student with accurate data "
                "processing, spreadsheet validation, and automated QA skills in Excel, SQL, and Python."
            ),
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
                context="Part-time reporting role supporting weekly operations.",
                bullets=[
                    EvidenceItem(
                        id="exp_01_b1",
                        category="experience",
                        text=(
                            "Cleaned and reconciled weekly operational spreadsheets across 1,200+ "
                            "records in Excel, cutting reporting turnaround time by 35%."
                        ),
                        tags=["excel", "data quality", "reporting", "data ops"],
                        metrics=["1,200+ records", "35%"],
                        source="candidate_cv",
                    ),
                    EvidenceItem(
                        id="exp_01_b2",
                        category="experience",
                        text=(
                            "Built repeatable summary dashboards tracking customer demand, pricing "
                            "variance, and weekly revenue trends for team leads."
                        ),
                        tags=["dashboard", "pricing", "commercial", "reporting", "bi"],
                        metrics=["weekly revenue trends"],
                        source="candidate_cv",
                    ),
                    EvidenceItem(
                        id="exp_01_b3",
                        category="experience",
                        text=(
                            "Automated duplicate checks across 15k records, saving 6 hours per week."
                        ),
                        tags=["automation", "data quality", "data ops"],
                        metrics=["15k records", "6 hours"],
                        source="candidate_cv",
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
                tags=["economics", "pricing", "sql", "python", "power bi", "forecasting", "commercial"],
                summary="End-to-end econometric and BI analysis of category price elasticity and promotional lift.",
                bullets=[
                    EvidenceItem(
                        id="proj_01_b1",
                        category="project",
                        text=(
                            "Queried and joined 250k transaction rows in SQL and Python "
                            "(pandas/statsmodels) to estimate category-level price elasticity."
                        ),
                        tags=["sql", "python", "econometrics", "pricing", "data analysis"],
                        metrics=["250k transaction rows"],
                        source="github_repo",
                    ),
                    EvidenceItem(
                        id="proj_01_b2",
                        category="project",
                        text=(
                            "Published an interactive Power BI dashboard surfacing margin-at-risk "
                            "SKUs and weekly demand variance."
                        ),
                        tags=["power bi", "dashboard", "demand planning", "commercial", "bi"],
                        metrics=[],
                        source="github_repo",
                    ),
                ],
            ),
            CandidateProject(
                id="proj_02",
                name="Automated CRM & Master-Data Hygiene Pipeline",
                url="https://github.com/janedoe/crm-data-hygiene",
                tech=["Python", "SQLite", "Excel"],
                tags=["data ops", "data quality", "crm", "revops", "automation"],
                summary="Deterministic deduplication, schema validation, and exception reporting pipeline.",
                bullets=[
                    EvidenceItem(
                        id="proj_02_b1",
                        category="project",
                        text=(
                            "Automated duplicate detection, address normalisation, and missing-field "
                            "alerts across 15k synthetic CRM account records."
                        ),
                        tags=["data quality", "crm", "revops", "data ops", "python"],
                        metrics=["15k records"],
                        source="github_repo",
                    )
                ],
            ),
            CandidateProject(
                id="proj_03",
                name="Mobile Weather Toy App",
                url="",
                tech=["Kotlin"],
                tags=["mobile", "hobby"],
                summary="A small personal Android weather widget.",
                bullets=[
                    EvidenceItem(
                        id="proj_03_b1",
                        category="project",
                        text="Built a small mobile weather widget for personal use with local forecasts.",
                        tags=["mobile"],
                        metrics=[],
                        source="personal",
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
                "R / Econometrics",
            ],
            "Business & Operations": [
                "Data Cleaning & QA",
                "KPI Reporting & Dashboards",
                "Pricing & Demand Analysis",
                "CRM Data Hygiene",
                "Economic & Market Research",
            ],
        },
        "answer_bank": ScreeningAnswerBank(),
        "languages": ["English"],
        "certifications": [],
        "awards": [],
    }
    data.update(overrides)
    return CandidateProfile.model_validate(data)


def make_job(job_id: int = 1, title: str = "Junior Data Analyst", company: str = "Acme Retail") -> dict[str, Any]:
    return {
        "id": job_id,
        "title": title,
        "company": company,
        "location": "Sydney, NSW",
        "description_md": JOB_DESCRIPTION,
        "skills": ["SQL", "Python", "Power BI"],
    }


def _pdf_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def write_pdf(path: Path, pages: list[list[str]]) -> Path:
    """Create a valid multi-page PDF with extractable text using pypdf."""

    writer = PdfWriter()
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    font_ref = writer._add_object(font)
    for lines in pages:
        page = writer.add_blank_page(width=595, height=842)
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
        )
        parts: list[str] = []
        y = 790
        for line in lines:
            parts.append(f"BT /F1 10 Tf 40 {y} Td ({_pdf_escape(line)}) Tj ET")
            y -= 14
        stream = DecodedStreamObject()
        stream.set_data("\n".join(parts).encode("latin-1", errors="replace"))
        page[NameObject("/Contents")] = writer._add_object(stream)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as fh:
        writer.write(fh)
    return path


def make_runtime_config(
    tmp_path: Path,
    profile: CandidateProfile | None = None,
    *,
    autonomy: str = "approval_required",
    chromium_path: str | None = None,
) -> RuntimeConfig:
    profile = profile or make_profile()
    home = tmp_path / "home"
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "profile.yaml").write_text(
        yaml.safe_dump(profile.model_dump(mode="json"), sort_keys=False), encoding="utf-8"
    )
    (cfg_dir / "rubric.yaml").write_text(
        yaml.safe_dump(RUBRIC, sort_keys=False), encoding="utf-8"
    )
    pipeline_data = {
        "autonomy": {"mode": autonomy},
        "notifications": {"channel": "telegram"},
        "browser": {
            "chromium_executable": chromium_path or str(tmp_path / "no-such-chromium")
        },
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
    ats_vendor: str | None = "greenhouse",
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
        ats_vendor=ats_vendor,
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


# ---------------------------------------------------------------------------
# 1. Profile validation + CV import
# ---------------------------------------------------------------------------
def test_validate_profile_accepts_clean_profile() -> None:
    ok, errors, warnings = validate_profile(make_profile())
    assert ok is True
    assert errors == []
    assert isinstance(warnings, list)


def test_validate_profile_rejects_placeholders_and_missing_contact() -> None:
    placeholder = make_profile(
        name="[YOUR_FULL_NAME]",
        email="example@example.com",
        phone="",
    )
    ok, errors, _ = validate_profile(placeholder)
    assert ok is False
    joined = " ".join(errors)
    assert "placeholder" in joined.lower()
    assert "example@example.com" in joined
    assert "Missing candidate phone" in joined

    missing_all = make_profile(name="", email="", phone="")
    ok2, errors2, _ = validate_profile(missing_all)
    assert ok2 is False
    joined2 = " ".join(errors2)
    assert "Missing candidate name" in joined2
    assert "Missing candidate email" in joined2
    assert "Missing candidate phone" in joined2

    placeholder_uni = make_profile()
    placeholder_uni.education[0].institution = "[YOUR_UNIVERSITY]"
    ok3, errors3, _ = validate_profile(placeholder_uni)
    assert ok3 is False
    assert any("[YOUR_UNIVERSITY]" in e for e in errors3)


def test_validate_profile_rejects_duplicate_evidence_ids() -> None:
    profile = make_profile()
    profile.experience[0].bullets[0].id = "dup_id"
    profile.projects[0].bullets[0].id = "dup_id"
    ok, errors, _ = validate_profile(profile)
    assert ok is False
    assert any("Duplicate evidence ID" in e and "dup_id" in e for e in errors)


SAMPLE_CV_TEXT = """JANE DOE
jane.doe@university.edu | +61 400 123 456 | Sydney, NSW
linkedin.com/in/janedoe | github.com/janedoe
Bachelor of Commerce (Economics & Data Analytics) Student | SQL, Python, Excel

SUMMARY
Commerce student focused on data analytics, SQL and Python reporting for commercial decisions.

SKILLS
Data & Analytics: SQL, Python, Excel, Power BI
Business: Data Quality, CRM, Market Research

EXPERIENCE
Data & Reporting Assistant
Campus Retail Society, Sydney NSW | Feb 2025 - Present
- Cleaned and reconciled weekly operational spreadsheets across 1,200+ records in Excel, cutting reporting turnaround time by 35%.
- Built repeatable summary dashboards tracking pricing variance and weekly revenue trends.
- Automated duplicate checks saving 6 hours per week.

PROJECTS
Australian Retail Demand & Pricing Elasticity Analysis
https://github.com/janedoe/retail-pricing
- Queried and joined 250k transaction rows in SQL and Python to estimate price elasticity.
- Built a Power BI dashboard to present margin findings.

EDUCATION
Bachelor of Commerce (Economics & Data Analytics)
University of Sydney | 2024 - 2027
Coursework: Econometrics, Database Management (SQL), Business Statistics
"""


def test_import_cv_text_extracts_contact_skills_and_evidence_ids(tmp_path: Path) -> None:
    out_path = tmp_path / "imported_profile.yaml"
    profile = import_cv_text_to_profile(SAMPLE_CV_TEXT, out_path=out_path)

    assert profile.name.upper() == "JANE DOE"
    assert profile.email == "jane.doe@university.edu"
    assert "400" in profile.phone and profile.phone.startswith("+61")
    assert "linkedin.com/in/janedoe" in profile.linkedin_url
    assert "github.com/janedoe" in profile.github_url
    assert profile.city == "Sydney"

    flat_skills = " ".join(v for items in profile.skills.values() for v in items)
    for skill in ("SQL", "Python", "Excel", "Power BI"):
        assert skill in flat_skills

    assert profile.experience, "expected parsed experience entries"
    exp = profile.experience[0]
    assert len(exp.bullets) == 3
    assert exp.bullets[0].id == "exp_01_b1"
    assert "1,200+" in exp.bullets[0].text
    assert exp.start_date and "2025" in exp.start_date
    assert exp.end_date == "Present"

    assert profile.projects, "expected parsed project entries"
    assert profile.projects[0].bullets[0].id == "proj_01_b1"
    assert "250k" in profile.projects[0].bullets[0].text

    assert profile.education, "expected parsed education entry"
    assert "Bachelor" in profile.education[0].degree
    assert "University of Sydney" in profile.education[0].institution
    assert profile.education[0].expected_graduation == "2027"
    assert any("Econometrics" in c for c in profile.education[0].relevant_coursework)

    evidence = profile.all_evidence_map()
    assert "exp_01_b1" in evidence
    assert "proj_01_b1" in evidence
    assert "edu_01" in evidence

    assert out_path.exists()
    reloaded = CandidateProfile.model_validate(
        yaml.safe_load(out_path.read_text(encoding="utf-8"))
    )
    assert reloaded.email == profile.email
    assert reloaded.experience[0].bullets[0].id == "exp_01_b1"


def test_import_cv_file_supports_text_and_pdf(tmp_path: Path) -> None:
    txt_path = tmp_path / "cv.txt"
    txt_path.write_text(SAMPLE_CV_TEXT, encoding="utf-8")
    from_txt = import_cv_file_to_profile(txt_path, out_path=tmp_path / "txt_profile.yaml")
    assert from_txt.email == "jane.doe@university.edu"
    assert (tmp_path / "txt_profile.yaml").exists()

    pdf_path = tmp_path / "cv.pdf"
    write_pdf(
        pdf_path,
        [
            [
                "JANE DOE",
                "jane.doe@university.edu | +61 400 123 456",
                "SKILLS",
                "SQL, Python, Excel",
                "EXPERIENCE",
                "Data Assistant",
                "Campus Retail Society | 2025 - Present",
                "- Cleaned records across 1,200+ rows in Excel.",
                "EDUCATION",
                "Bachelor of Commerce",
                "University of Sydney | 2024 - 2027",
            ]
        ],
    )
    from_pdf = import_cv_file_to_profile(pdf_path)
    assert from_pdf.email == "jane.doe@university.edu"
    assert from_pdf.experience
    assert from_pdf.experience[0].bullets[0].id == "exp_01_b1"

    with pytest.raises(FileNotFoundError):
        import_cv_file_to_profile(tmp_path / "missing.pdf")


# ---------------------------------------------------------------------------
# 2. Claim verification
# ---------------------------------------------------------------------------
def test_deterministic_plan_passes_claim_verification() -> None:
    profile = make_profile()
    job = make_job()
    plan = build_deterministic_tailoring_plan(job, profile)
    passed, errors, warnings = verify_tailoring_plan(plan, profile, RUBRIC)
    assert passed is True, errors
    assert errors == []
    assert warnings == []


def test_claims_reject_fabricated_metrics_and_years() -> None:
    profile = make_profile()
    job = make_job()
    base = build_deterministic_tailoring_plan(job, profile)

    data = base.model_dump()
    data["experience"][0]["bullets"][0]["text"] = (
        "Cleaned and reconciled weekly operational spreadsheets across 1,200+ records in Excel, "
        "cutting reporting turnaround time by 99%."
    )
    bad_metric = TailoringPlan.model_validate(data)
    passed, errors, _ = verify_tailoring_plan(bad_metric, profile, RUBRIC)
    assert passed is False
    assert any("99%" in e for e in errors)

    data2 = base.model_dump()
    data2["experience"][0]["bullets"][0]["text"] = (
        "Cleaned weekly spreadsheets across 1,200+ records in 2031, cutting turnaround time by 35%."
    )
    bad_year = TailoringPlan.model_validate(data2)
    passed2, errors2, _ = verify_tailoring_plan(bad_year, profile, RUBRIC)
    assert passed2 is False
    assert any("2031" in e for e in errors2)

    # Evidence-backed numbers (35%, 1,200+, 15k, 250k, education years 2024/2027) remain valid.
    data3 = base.model_dump()
    data3["experience"][0]["bullets"][0]["text"] = (
        "Cleaned and reconciled 1,200+ records in Excel by 35% in 2025; expected graduation 2027."
    )
    data3["projects"][0]["bullets"][0]["text"] = (
        "Queried 250k transaction rows in SQL and Python to estimate price elasticity."
    )
    ok_plan = TailoringPlan.model_validate(data3)
    passed3, errors3, _ = verify_tailoring_plan(ok_plan, profile, RUBRIC)
    assert passed3 is True, errors3


def test_claims_reject_unknown_evidence_parent_and_cover_ids() -> None:
    profile = make_profile()
    job = make_job()
    base = build_deterministic_tailoring_plan(job, profile)

    # Summary unknown evidence id
    data = base.model_dump()
    data["summary_evidence_ids"] = ["ghost_summary_ev"]
    _, errors, _ = verify_tailoring_plan(TailoringPlan.model_validate(data), profile, RUBRIC)
    assert any("ghost_summary_ev" in e for e in errors)

    # Experience bullet unknown id + unknown experience id
    data = base.model_dump()
    data["experience"][0]["experience_id"] = "exp_ghost"
    data["experience"][0]["bullets"][0]["evidence_id"] = "ghost_exp_ev"
    _, errors, _ = verify_tailoring_plan(TailoringPlan.model_validate(data), profile, RUBRIC)
    assert any("exp_ghost" in e for e in errors)
    assert any("ghost_exp_ev" in e for e in errors)

    # Project bullet unknown id + unknown project id
    data = base.model_dump()
    data["projects"][0]["project_id"] = "proj_ghost"
    data["projects"][0]["bullets"][0]["evidence_id"] = "ghost_proj_ev"
    _, errors, _ = verify_tailoring_plan(TailoringPlan.model_validate(data), profile, RUBRIC)
    assert any("proj_ghost" in e for e in errors)
    assert any("ghost_proj_ev" in e for e in errors)

    # Cover letter paragraph unknown evidence id
    data = base.model_dump()
    data["cover_letter_paragraphs"][0]["evidence_ids"] = ["ghost_cover_ev"]
    _, errors, _ = verify_tailoring_plan(TailoringPlan.model_validate(data), profile, RUBRIC)
    assert any("ghost_cover_ev" in e for e in errors)

    # Empty paragraph evidence ids produces warning, not error
    data = base.model_dump()
    data["cover_letter_paragraphs"][0]["evidence_ids"] = []
    passed, errors, warnings = verify_tailoring_plan(
        TailoringPlan.model_validate(data), profile, RUBRIC
    )
    assert passed is True
    assert any("cites no evidence IDs" in w for w in warnings)


def test_claims_reject_cliches_em_dashes_and_placeholders() -> None:
    profile = make_profile()
    job = make_job()
    base = build_deterministic_tailoring_plan(job, profile)

    data = base.model_dump()
    data["experience"][0]["bullets"][0]["text"] = (
        "Passionate about clean data, built repeatable Excel reporting workflows."
    )
    _, errors, _ = verify_tailoring_plan(TailoringPlan.model_validate(data), profile, RUBRIC)
    assert any("passionate about" in e.lower() for e in errors)

    data2 = base.model_dump()
    data2["cover_letter_paragraphs"][1]["text"] = (
        "At Campus Retail Society, I cleaned data \u2014 and built dashboards for team leads."
    )
    _, errors2, _ = verify_tailoring_plan(TailoringPlan.model_validate(data2), profile, RUBRIC)
    assert any("Em dash" in e for e in errors2)

    data3 = base.model_dump()
    data3["experience"][0]["bullets"][0]["text"] = (
        "Cleaned records for {{company}} and [YOUR_TEAM] in Excel with 35% faster reporting."
    )
    _, errors3, _ = verify_tailoring_plan(TailoringPlan.model_validate(data3), profile, RUBRIC)
    assert any("{{" in e for e in errors3)
    assert any("[YOUR_" in e for e in errors3)


def test_claims_reject_target_title_metric_laundering() -> None:
    profile = make_profile()
    base = build_deterministic_tailoring_plan(make_job(), profile)

    data = base.model_dump()
    data["target_title"] = "Data Analyst 99% 500k"
    passed, errors, _ = verify_tailoring_plan(
        TailoringPlan.model_validate(data), profile, RUBRIC
    )
    assert passed is False
    assert any("99%" in e or "500k" in e for e in errors)

    data2 = base.model_dump()
    data2["target_title"] = "Data Analyst 99% 500k"
    data2["summary_text"] = (
        "Bachelor of Commerce student majoring in Economics and Data Analytics with "
        "hands-on experience building SQL, Python, Excel, and BI reporting workflows "
        "for commercial and operational decision-making, delivering 99% accuracy on 500k records."
    )
    passed2, errors2, _ = verify_tailoring_plan(
        TailoringPlan.model_validate(data2), profile, RUBRIC
    )
    assert passed2 is False
    assert any("99%" in e for e in errors2)


def test_claims_reject_fabricated_currency_and_unit_swaps() -> None:
    profile = make_profile()
    base = build_deterministic_tailoring_plan(make_job(), profile)

    data = base.model_dump()
    data["cover_letter_paragraphs"][1]["text"] = (
        "At Campus Retail Society, I cleaned and reconciled weekly records in Excel and "
        "cut reporting turnaround time, with pay expectations of A$45/hr."
    )
    passed, errors, _ = verify_tailoring_plan(
        TailoringPlan.model_validate(data), profile, RUBRIC
    )
    assert passed is False
    assert any("A$45/hr" in e or "45" in e for e in errors)

    # Only 35% exists in evidence; a currency $35 must not validate against it.
    data2 = base.model_dump()
    data2["experience"][0]["bullets"][0]["text"] = (
        "Cleaned and reconciled weekly operational spreadsheets across 1,200+ records in Excel, "
        "cutting reporting turnaround time by $35."
    )
    passed2, errors2, _ = verify_tailoring_plan(
        TailoringPlan.model_validate(data2), profile, RUBRIC
    )
    assert passed2 is False
    assert any("$35" in e for e in errors2)

    # Answer-bank currency values validate only with their real amount/unit.
    data3 = base.model_dump()
    data3["screening_answers"]["expected_hourly_aud"] = "A$32/hr"
    passed3, errors3, _ = verify_tailoring_plan(
        TailoringPlan.model_validate(data3), profile, RUBRIC
    )
    assert passed3 is True, errors3

    data4 = base.model_dump()
    data4["screening_answers"]["expected_hourly_aud"] = "A$45/hr"
    passed4, errors4, _ = verify_tailoring_plan(
        TailoringPlan.model_validate(data4), profile, RUBRIC
    )
    assert passed4 is False
    assert any("A$45/hr" in e for e in errors4)


def test_claims_validate_target_title_and_selected_skills_text() -> None:
    profile = make_profile()
    base = build_deterministic_tailoring_plan(make_job(), profile)
    data = base.model_dump()
    data["target_title"] = "Passionate about Data Analyst \u2014 [YOUR_ROLE]"
    data["selected_skills"]["Data & Analytics"][0] = "Synergy {{skill}}"
    passed, errors, _ = verify_tailoring_plan(
        TailoringPlan.model_validate(data), profile, RUBRIC
    )
    assert passed is False
    joined = " | ".join(errors)
    assert "target_title" in joined
    assert "selected_skills" in joined
    assert "passionate about" in joined.lower()
    assert "synergy" in joined.lower()
    assert "Em dash" in joined
    assert "{{" in joined
    assert "[YOUR_" in joined


def test_claims_reject_unknown_outreach_fields_and_empty_outreach_warns() -> None:
    profile = make_profile()
    job = make_job()
    base = build_deterministic_tailoring_plan(job, profile)

    data = base.model_dump()
    data["outreach_note"] = "Hi Acme team, I applied for the role \u2014 keen to chat."
    _, errors, _ = verify_tailoring_plan(TailoringPlan.model_validate(data), profile, RUBRIC)
    assert any("Em dash" in e for e in errors)

    data2 = base.model_dump()
    data2["outreach_note"] = ""
    passed, _errors2, warnings = verify_tailoring_plan(
        TailoringPlan.model_validate(data2), profile, RUBRIC
    )
    assert passed is True
    assert any("Outreach note is empty" in w for w in warnings)


# ---------------------------------------------------------------------------
# 3. Keyword extraction + deterministic tailoring plan
# ---------------------------------------------------------------------------
def test_extract_jd_keywords_extracts_canonical_data_econ_skills() -> None:
    jd = (
        "We are seeking a Junior Data Analyst with strong SQL, Python, Excel and Power BI skills. "
        "Experience with CRM data quality, pricing analysis, econometrics and stakeholder "
        "management is a plus. Familiarity with Tableau and dbt is desirable."
    )
    keywords = extract_jd_keywords(jd)
    for expected in (
        "SQL",
        "Python",
        "Excel",
        "Power BI",
        "CRM",
        "Data Quality",
        "Pricing",
        "Econometrics",
        "Stakeholder Management",
        "Tableau",
        "dbt",
    ):
        assert expected in keywords
    assert len(keywords) == len(set(keywords))
    assert extract_jd_keywords(jd) == keywords
    assert "R" not in keywords
    assert extract_jd_keywords("") == []


def test_deterministic_plan_selects_relevant_bullets_projects_and_variant() -> None:
    profile = make_profile()
    job = make_job()
    plan = build_deterministic_tailoring_plan(job, profile)

    assert plan.job_id == job["id"]
    assert plan.target_title == job["title"]
    assert plan.template_name == "student_ats_1p"

    # Relevant commercial/data project first, CRM project second, toy app excluded.
    project_ids = [entry.project_id for entry in plan.projects]
    assert project_ids == ["proj_01", "proj_02"]
    assert "proj_03" not in project_ids

    # Top experience bullets selected from evidence with exact IDs.
    assert [e.experience_id for e in plan.experience] == ["exp_01"]
    bullet_ids = [b.evidence_id for b in plan.experience[0].bullets]
    assert "exp_01_b1" in bullet_ids
    assert "exp_01_b2" in bullet_ids
    evidence = profile.all_evidence_map()
    for bullet in plan.experience[0].bullets:
        assert bullet.evidence_id in evidence
        assert bullet.text == evidence[bullet.evidence_id].text

    # Matching summary variant selected for a commercial data analyst JD.
    assert plan.summary_text in profile.summary_variants.values()
    assert plan.summary_text.startswith("Bachelor of Commerce student majoring in Economics")

    # Skills selected from real profile skills matching JD tools.
    flat_selected = " ".join(v for items in plan.selected_skills.values() for v in items)
    assert "SQL" in flat_selected
    assert "Python" in flat_selected
    assert "Power BI" in flat_selected

    # Cover letter paragraphs cite valid evidence, no cliches/dashes.
    assert 2 <= len(plan.cover_letter_paragraphs) <= 4
    for para in plan.cover_letter_paragraphs:
        assert 20 <= len(para.text) <= 700
        assert para.evidence_ids
        assert all(eid in evidence for eid in para.evidence_ids)
        assert "\u2014" not in para.text
        assert "passionate about" not in para.text.lower()

    # Crisp ~90 word outreach note.
    word_count = len(plan.outreach_note.split())
    assert 75 <= word_count <= 110, f"outreach note had {word_count} words: {plan.outreach_note}"
    assert "\u2014" not in plan.outreach_note

    # Fully deterministic.
    plan2 = build_deterministic_tailoring_plan(job, profile)
    assert plan2.model_dump() == plan.model_dump()

    passed, errors, _ = verify_tailoring_plan(plan, profile, RUBRIC)
    assert passed is True, errors


def test_deterministic_plan_variant_choice_for_ops_bi_and_entry_lanes() -> None:
    profile = make_profile()

    ops_job = {
        "id": 2,
        "title": "CRM Data Operations Assistant",
        "company": "HubSpot Partner",
        "description_md": (
            "Maintain CRM and HubSpot records, master data, catalog hygiene, e-commerce reporting "
            "and business intelligence dashboards in Power BI and Tableau."
        ),
    }
    ops_plan = build_deterministic_tailoring_plan(ops_job, profile)
    assert ops_plan.summary_text == profile.summary_variants["remote_data_ops_bi"]

    entry_job = {
        "id": 3,
        "title": "Data Entry Clerk",
        "company": "Records Co",
        "description_md": "Accurate data entry, order entry, data processing and data capture.",
    }
    entry_plan = build_deterministic_tailoring_plan(entry_job, profile)
    assert entry_plan.summary_text == profile.summary_variants["remote_data_entry"]


def test_deterministic_plan_honours_evaluation_recommended_projects() -> None:
    profile = make_profile()
    job = {
        "id": 4,
        "title": "Analyst",
        "company": "General Co",
        "description_md": "General analytical role.",
    }
    plan = build_deterministic_tailoring_plan(
        job, profile, evaluation={"recommended_projects": ["proj_03"]}
    )
    assert plan.projects[0].project_id == "proj_03"
    passed, errors, _ = verify_tailoring_plan(plan, profile, RUBRIC)
    assert passed is True, errors


def test_deterministic_plan_unwraps_nested_scores_submission() -> None:
    profile = make_profile()
    job = {
        "id": 14,
        "title": "General Analyst",
        "company": "Nested Co",
        "description_md": "General analytical role.",
    }
    evaluation = {
        "scores_json": {
            "submission": {
                "company_specific_hook": (
                    "Nested Co's retail pricing dashboards align with my elasticity project."
                ),
                "recommended_projects": ["proj_02"],
                "required_keywords": ["CRM"],
            },
            "computed": {"fit_score": 81.0},
        }
    }
    plan = build_deterministic_tailoring_plan(job, profile, evaluation)
    assert plan.projects[0].project_id == "proj_02"
    assert "Nested Co's retail pricing dashboards" in plan.cover_letter_paragraphs[0].text
    passed, errors, _ = verify_tailoring_plan(plan, profile, RUBRIC)
    assert passed is True, errors


# ---------------------------------------------------------------------------
# 4. HTML rendering + outreach templates
# ---------------------------------------------------------------------------
def test_render_html_documents_is_ats_safe_and_linear(tmp_path: Path) -> None:
    profile = make_profile()
    job = make_job()
    plan = build_deterministic_tailoring_plan(job, profile)
    cv_path, cover_path = render_html_documents(plan, profile, job, tmp_path)

    assert cv_path.exists() and cover_path.exists()
    assert cv_path.name == "cv.html"
    assert cover_path.name == "cover_letter.html"
    cv_html = cv_path.read_text(encoding="utf-8")
    cover_html = cover_path.read_text(encoding="utf-8")

    for html in (cv_html, cover_html):
        assert "http://" not in html
        assert "https://" not in html
        assert "<script" not in html.lower()
        assert "<link" not in html.lower()
        assert "<svg" not in html.lower()
        assert "<img" not in html.lower()
        assert "display: flex" not in html
        assert "display:flex" not in html
        assert "display: grid" not in html
        assert "display:grid" not in html
        assert "::before" not in html
        assert "grid-template" not in html
        assert profile.email in html
        assert profile.phone in html
        assert profile.name in html
        assert "\u2014" not in html

    assert "@page" in cv_html
    assert "size: A4" in cv_html
    assert "Inter, Liberation Sans, DejaVu Sans, Arial, sans-serif" in cv_html
    assert "<h1>Jane Doe</h1>" in cv_html
    assert "<h2>Summary</h2>" in cv_html
    assert "<h2>Experience</h2>" in cv_html
    assert "<ul>" in cv_html and "<li>" in cv_html
    assert "1,200+ records" in cv_html
    assert "Australian Retail Demand" in cv_html
    assert "<h2>Summary</h2>" not in cv_html[: cv_html.index("Jane Doe")]
    assert cv_html.index("Jane Doe") < cv_html.index("<h2>Summary</h2>")

    assert "Dear Hiring Team," in cover_html
    assert "Sincerely," in cover_html
    assert cover_html.index("Jane Doe") < cover_html.index("Dear Hiring Team,")
    assert plan.cover_letter_paragraphs[0].text in html_lib.unescape(cover_html)

    # Letter page format respected.
    letter_profile = profile.model_copy(update={"page_format": "Letter"})
    letter_dir = tmp_path / "letter"
    lcv, _ = render_html_documents(plan, letter_profile, job, letter_dir)
    assert "size: Letter" in lcv.read_text(encoding="utf-8")


def test_outreach_templates_yaml_has_four_sharp_templates() -> None:
    templates = load_yaml(REPO_ROOT / "templates" / "outreach_templates.yaml")
    items = templates["templates"]
    assert set(items) == {
        "hiring_manager_post_apply",
        "recruiter_post_apply",
        "alumni_warm_question",
        "follow_up_5_day",
    }
    for tpl in items.values():
        body = tpl["body"]
        words = len(body.split())
        assert 75 <= words <= 110, f"{tpl['id']} has {words} words"
        assert "{{" not in body
        assert "\u2014" not in body
        assert "passionate about" not in body.lower()
        assert "leverage my skills" not in body.lower()


# ---------------------------------------------------------------------------
# 5. Chromium + DOCX renderers
# ---------------------------------------------------------------------------
def test_find_chromium_executable_handles_pointer_file_binary_and_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = make_runtime_config(tmp_path)
    monkeypatch.setattr(renderer_chromium.shutil, "which", lambda name: None)
    assert find_chromium_executable(cfg) is None

    # Direct binary (ELF-like) executable path
    binary = tmp_path / "fake-chromium-bin"
    binary.write_bytes(b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 32)
    binary.chmod(0o755)
    cfg_bin = make_runtime_config(
        tmp_path / "bin_cfg", chromium_path=str(binary)
    )
    monkeypatch.setattr(renderer_chromium.shutil, "which", lambda name: None)
    assert find_chromium_executable(cfg_bin) == str(binary)

    # Text pointer file containing the path (Hermes Docker style)
    pointer = tmp_path / "chromium-executable-path"
    pointer.write_text(str(binary) + "\n", encoding="utf-8")
    cfg_ptr = make_runtime_config(
        tmp_path / "ptr_cfg", chromium_path=str(pointer)
    )
    monkeypatch.setattr(renderer_chromium.shutil, "which", lambda name: None)
    assert find_chromium_executable(cfg_ptr) == str(binary)

    # Pointer to a missing target falls through cleanly
    bad_pointer = tmp_path / "bad-pointer"
    bad_pointer.write_text("/no/such/chromium\n", encoding="utf-8")
    cfg_bad = make_runtime_config(
        tmp_path / "bad_cfg", chromium_path=str(bad_pointer)
    )
    monkeypatch.setattr(renderer_chromium.shutil, "which", lambda name: None)
    assert find_chromium_executable(cfg_bad) is None


def test_render_html_to_pdf_unavailable_and_cli_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = make_runtime_config(tmp_path)
    html = tmp_path / "cv.html"
    html.write_text("<html><body>Hello</body></html>", encoding="utf-8")
    pdf = tmp_path / "cv.pdf"

    monkeypatch.setattr(renderer_chromium, "_render_with_playwright", lambda *a, **k: False)
    monkeypatch.setattr(renderer_chromium, "find_chromium_executable", lambda c: None)
    ok, reason = render_html_to_pdf(html, pdf, cfg)
    assert ok is False
    assert reason == "chromium_unavailable"
    assert not pdf.exists()

    # CLI fallback writes a PDF and receives zero-network local file URI
    captured: dict[str, Any] = {}

    class FakeProc:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(cmd: list[str], **kwargs: Any) -> FakeProc:
        captured["cmd"] = cmd
        for arg in cmd:
            if arg.startswith("--print-to-pdf="):
                target = Path(arg.split("=", 1)[1])
                target.write_bytes(b"%PDF-1.4 fake")
        return FakeProc()

    monkeypatch.setattr(renderer_chromium, "find_chromium_executable", lambda c: "/usr/bin/chromium")
    monkeypatch.setattr(renderer_chromium.subprocess, "run", fake_run)
    ok2, reason2 = render_html_to_pdf(html, pdf, cfg)
    assert ok2 is True
    assert reason2 == "chromium_cli"
    assert pdf.exists()
    assert any(arg.startswith("--print-to-pdf=") for arg in captured["cmd"])
    assert any(arg.startswith("file://") for arg in captured["cmd"])
    assert "--host-resolver-rules=MAP * ~NOTFOUND" in captured["cmd"]
    assert "--disable-background-networking" in captured["cmd"]
    assert "--disable-extensions" in captured["cmd"]
    assert "--disable-component-update" in captured["cmd"]
    assert "--disable-sync" in captured["cmd"]
    if renderer_chromium._needs_no_sandbox():
        assert "--no-sandbox" in captured["cmd"]
    else:
        assert "--no-sandbox" not in captured["cmd"]

    ok3, reason3 = render_html_to_pdf(tmp_path / "missing.html", pdf, cfg)
    assert ok3 is False
    assert reason3 == "html_missing"


def test_render_docx_cv_and_cover_are_ats_safe(tmp_path: Path) -> None:
    profile = make_profile()
    job = make_job()
    plan = build_deterministic_tailoring_plan(job, profile)

    cv_path = tmp_path / "cv.docx"
    cover_path = tmp_path / "cover.docx"
    assert render_cv_docx(plan, profile, cv_path) == cv_path
    assert render_cover_docx(plan, profile, job, cover_path) == cover_path
    assert cv_path.exists() and cover_path.exists()

    cv_doc = Document(str(cv_path))
    cover_doc = Document(str(cover_path))
    assert len(cv_doc.tables) == 0
    assert len(cover_doc.tables) == 0
    assert "txbxContent" not in cv_doc.element.xml
    assert "txbxContent" not in cover_doc.element.xml

    cv_text = "\n".join(p.text for p in cv_doc.paragraphs)
    cover_text = "\n".join(p.text for p in cover_doc.paragraphs)

    assert profile.name in cv_text
    assert profile.email in cv_text
    assert profile.phone in cv_text
    assert plan.summary_text in cv_text
    assert plan.experience[0].bullets[0].text in cv_text
    assert "EXPERIENCE" in cv_text
    assert "PROJECTS" in cv_text
    assert "EDUCATION" in cv_text
    assert "1,200+ records" in cv_text
    # Bullets use a real Word list style, not literal bullet characters in normal paragraphs.
    assert any(p.style.name == "List Bullet" for p in cv_doc.paragraphs)
    assert "\u2014" not in cv_text

    assert profile.name in cover_text
    assert profile.email in cover_text
    assert profile.phone in cover_text
    assert plan.cover_letter_salutation in cover_text
    assert plan.cover_letter_paragraphs[0].text in cover_text
    assert "Acme Retail" in cover_text
    assert "Sincerely," in cover_text
    assert "\u2014" not in cover_text


# ---------------------------------------------------------------------------
# 6. Mechanical QA with pypdf fixtures
# ---------------------------------------------------------------------------
def _good_cv_lines(profile: CandidateProfile) -> list[str]:
    return [
        profile.name,
        f"{profile.email} | {profile.phone}",
        "SUMMARY",
        "Commerce student building SQL, Python and Power BI reporting workflows.",
        "SKILLS",
        "SQL, Python, Excel, Power BI",
        "EXPERIENCE",
        "Campus Retail Society",
        "Cleaned and reconciled 1,200+ records in Excel by 35%.",
        "EDUCATION",
        "University of Sydney",
    ]


def _good_cover_lines(profile: CandidateProfile) -> list[str]:
    return [
        profile.name,
        f"{profile.email} | {profile.phone}",
        "Dear Hiring Team,",
        "I am applying for the Junior Data Analyst role at Acme Retail.",
        "Sincerely,",
        profile.name,
    ]


def test_qa_passes_valid_pdfs_and_reports_honest_missing_keywords(tmp_path: Path) -> None:
    profile = make_profile()
    job = {
        "id": 5,
        "title": "Junior Data Analyst",
        "company": "Acme Retail",
        "description_md": "Requires SQL, Python and Tableau experience.",
    }
    plan = build_deterministic_tailoring_plan(job, profile)
    cv_html, cover_html = render_html_documents(plan, profile, job, tmp_path / "html")
    cv_pdf = write_pdf(tmp_path / "cv.pdf", [_good_cv_lines(profile)])
    cover_pdf = write_pdf(tmp_path / "cover.pdf", [_good_cover_lines(profile)])

    report = run_document_qa(cv_pdf, cv_html, cover_pdf, cover_html, profile, job, RUBRIC)
    assert report.passed is True, report.errors
    assert report.cv_pages == 1
    assert report.cover_pages == 1
    assert report.matched_keywords == ["SQL", "Python"]
    assert report.honest_missing_keywords == ["Tableau"]
    assert report.keyword_coverage_pct == pytest.approx(66.7, abs=0.1)
    assert any("Tableau" in w for w in report.warnings)
    # Missing skill must never become a QA failure.
    assert all(check.passed for check in report.checks)
    check_names = {c.name for c in report.checks}
    assert {
        "cv_pdf_page_limit",
        "cover_pdf_single_page",
        "cv_pdf_text_layer_clean",
        "cv_pdf_literal_contact",
        "cv_pdf_reading_order",
        "cover_pdf_literal_contact",
        "cover_pdf_reading_order",
        "keyword_coverage",
    } <= check_names


def test_qa_hard_fails_overflow_pages(tmp_path: Path) -> None:
    profile = make_profile()
    job = make_job()
    plan = build_deterministic_tailoring_plan(job, profile)
    cv_html, cover_html = render_html_documents(plan, profile, job, tmp_path / "html")

    cv_pdf = write_pdf(
        tmp_path / "cv_2p.pdf", [_good_cv_lines(profile), ["PAGE 2", "Extra content"]]
    )
    cover_pdf = write_pdf(
        tmp_path / "cover_2p.pdf", [_good_cover_lines(profile), ["PAGE 2", "Thanks again"]]
    )
    report = run_document_qa(cv_pdf, cv_html, cover_pdf, cover_html, profile, job, RUBRIC)
    assert report.passed is False
    assert report.cv_pages == 2
    assert report.cover_pages == 2
    assert any("cv_pdf_page_limit" in e for e in report.errors)
    assert any("cover_pdf_single_page" in e for e in report.errors)


def test_qa_detects_pdf_text_layer_garbage_contact_and_reading_order(tmp_path: Path) -> None:
    profile = make_profile()
    job = make_job()
    plan = build_deterministic_tailoring_plan(job, profile)
    cv_html, cover_html = render_html_documents(plan, profile, job, tmp_path / "html")

    # Garbage text layer (cid markers) + missing phone
    cv_garbage = write_pdf(
        tmp_path / "cv_garbage.pdf",
        [
            [
                profile.name,
                profile.email,
                "SUMMARY",
                "(cid:12) (cid:34) broken glyphs",
                "EXPERIENCE",
            ]
        ],
    )
    report = run_document_qa(cv_garbage, cv_html, None, cover_html, profile, job, RUBRIC)
    assert report.passed is False
    assert any("cv_pdf_text_layer_clean" in e for e in report.errors)
    assert any("cv_pdf_literal_contact" in e for e in report.errors)

    # Wrong reading order: section heading appears before candidate name
    cv_wrong_order = write_pdf(
        tmp_path / "cv_order.pdf",
        [
            [
                "SUMMARY",
                profile.name,
                f"{profile.email} | {profile.phone}",
                "EXPERIENCE",
            ]
        ],
    )
    report2 = run_document_qa(cv_wrong_order, cv_html, None, cover_html, profile, job, RUBRIC)
    assert report2.passed is False
    assert any("cv_pdf_reading_order" in e for e in report2.errors)

    # Cover letter name after salutation
    cover_wrong_order = write_pdf(
        tmp_path / "cover_order.pdf",
        [["Dear Hiring Team,", profile.name, f"{profile.email} | {profile.phone}"]],
    )
    report3 = run_document_qa(None, cv_html, cover_wrong_order, cover_html, profile, job, RUBRIC)
    assert report3.passed is False
    assert any("cover_pdf_reading_order" in e for e in report3.errors)


def test_qa_detects_html_cliches_em_dashes_placeholders(tmp_path: Path) -> None:
    profile = make_profile()
    job = make_job()
    plan = build_deterministic_tailoring_plan(job, profile)
    cv_html, cover_html = render_html_documents(plan, profile, job, tmp_path / "html")

    bad_html = tmp_path / "bad_cv.html"
    original = cv_html.read_text(encoding="utf-8")
    bad_html.write_text(
        original.replace(
            "</body>",
            "<p>Passionate about data \u2014 {{unresolved}} [YOUR_NAME]</p></body>",
        ),
        encoding="utf-8",
    )
    report = run_document_qa(None, bad_html, None, cover_html, profile, job, RUBRIC)
    assert report.passed is False
    errors_blob = " | ".join(report.errors).lower()
    assert "banned cliché" in errors_blob or "passionate about" in errors_blob
    assert "em dash" in errors_blob
    assert "placeholder" in errors_blob

    # Missing literal contact details in HTML fails too.
    no_contact = tmp_path / "no_contact.html"
    no_contact.write_text(
        original.replace(profile.email, "redacted").replace(profile.phone, "redacted"),
        encoding="utf-8",
    )
    report2 = run_document_qa(None, no_contact, None, cover_html, profile, job, RUBRIC)
    assert report2.passed is False
    assert any("cv_html_literal_contact" in e for e in report2.errors)


# ---------------------------------------------------------------------------
# 7. End-to-end pipeline into temp SQLite DB
# ---------------------------------------------------------------------------
def test_pipeline_render_and_qa_end_to_end_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(renderer_chromium, "find_chromium_executable", lambda _cfg: None)
    profile = make_profile()
    cfg = make_runtime_config(tmp_path, profile)
    store = JobStore(cfg.db_path)
    job_id = insert_job(
        store,
        key="job-123",
        title="Junior Data Analyst",
        company="Acme Retail",
        description=JOB_DESCRIPTION,
    )

    result = render_and_qa_job(job_id, cfg, store, generate_docx=True)
    assert result["qa_passed"] is True, result["errors"]
    assert result["passed"] is True
    assert result["state"] == "awaiting_approval"
    assert result["pipeline_state"] == "awaiting_approval"
    assert result["plan_source"] == "deterministic"
    assert result["pdf_rendered"] is False
    assert result["pdf_status"]["cv"]["reason"] == "chromium_unavailable"

    job_row = store.get_job(job_id)
    assert job_row is not None
    assert job_row["pipeline_state"] == "awaiting_approval"

    app_row = store.get_application_for_job(job_id)
    assert app_row is not None
    expected_key = f"app:job:{job_id}"
    assert app_row["idempotency_key"] == expected_key
    assert app_row["adapter_name"] == "greenhouse"
    assert app_row["status"] == "awaiting_approval"
    assert app_row["cv_document_id"] == result["documents"]["cv_html"]
    assert app_row["cover_document_id"] == result["documents"]["cover_html"]
    assert app_row["docx_document_id"] == result["documents"]["cv_docx"]
    assert app_row["tailoring_plan_json"]

    for kind in ("tailor_plan", "cv_html", "cover_html", "cv_docx", "cover_docx"):
        assert kind in result["documents"]
        doc_row = store.get_latest_document(job_id, kind)
        assert doc_row is not None
        assert doc_row["job_id"] == job_id
        assert doc_row["application_id"] == app_row["id"]
        path = Path(doc_row["file_path"])
        assert path.exists()
        assert path.parent == cfg.artifacts_dir / f"job_{job_id}"
        assert doc_row["content_hash"][:12] in path.name
        assert doc_row["qa_passed"] == 1
    assert "cv_pdf" not in result["documents"]

    # Artifacts directory contains content-addressed files only (plus maybe temp cleaned).
    artifact_names = sorted(p.name for p in (cfg.artifacts_dir / f"job_{job_id}").iterdir())
    assert any(name.startswith("cv_") and name.endswith(".html") for name in artifact_names)
    assert any(name.startswith("cover_letter_") and name.endswith(".docx") for name in artifact_names)

    # Outbox notification enqueued (awaiting approval).
    unsent = store.fetch_unsent_outbox(limit=10)
    assert len(unsent) == 1
    assert unsent[0]["job_id"] == job_id
    assert unsent[0]["application_id"] == app_row["id"]
    assert unsent[0]["severity"] == "approval"
    assert "Junior Data Analyst" in unsent[0]["title"]

    # Outreach draft saved.
    assert result["outreach_id"] is not None
    with store.read_conn() as conn:
        outreach_row = conn.execute(
            "SELECT * FROM outreach WHERE id = ?", (result["outreach_id"],)
        ).fetchone()
        assert outreach_row is not None
        assert outreach_row["job_id"] == job_id
        assert outreach_row["application_id"] == app_row["id"]
        assert outreach_row["recipient_role"] == "hiring_manager"
        assert outreach_row["status"] == "draft"
        assert len(outreach_row["body"].split()) >= 75

    # Events logged.
    with store.read_conn() as conn:
        events = [
            r["event_type"]
            for r in conn.execute(
                "SELECT event_type FROM events WHERE job_id = ? ORDER BY id", (job_id,)
            ).fetchall()
        ]
    assert "tailor.completed" in events

    # Rerun is idempotent: same application, same documents, no duplicate outbox/outreach.
    result2 = render_and_qa_job(job_id, cfg, store, generate_docx=True)
    assert result2["qa_passed"] is True
    assert result2["application_id"] == result["application_id"]
    assert result2["plan_source"] == "stored"
    assert result2["documents"] == result["documents"]
    assert result2["outreach_id"] == result["outreach_id"]
    with store.read_conn() as conn:
        app_count = conn.execute(
            "SELECT COUNT(*) AS c FROM applications WHERE job_id = ?", (job_id,)
        ).fetchone()["c"]
        outreach_count = conn.execute(
            "SELECT COUNT(*) AS c FROM outreach WHERE job_id = ?", (job_id,)
        ).fetchone()["c"]
    assert app_count == 1
    assert outreach_count == 1
    assert len(store.fetch_unsent_outbox(limit=10)) == 1


def test_pipeline_adapter_routing_idempotency_and_submitted_protection(tmp_path: Path) -> None:
    profile = make_profile()
    cfg = make_runtime_config(tmp_path, profile)
    store = JobStore(cfg.db_path)

    mail_job_id = insert_job(
        store,
        key="job-mail",
        title="Junior Data Analyst",
        company="Mail Co",
        description=JOB_DESCRIPTION,
        apply_url="mailto:jobs@mailco.test",
        ats_vendor=None,
    )
    mail_result = render_and_qa_job(mail_job_id, cfg, store, generate_docx=False)
    assert mail_result["qa_passed"] is True, mail_result["errors"]
    mail_app = store.get_application_for_job(mail_job_id)
    assert mail_app is not None
    assert mail_app["adapter_name"] == "direct_email"
    assert mail_app["idempotency_key"] == f"app:job:{mail_job_id}"

    gh_job_id = insert_job(
        store,
        key="job-gh",
        title="Junior Data Analyst",
        company="Greenhouse Co",
        description=JOB_DESCRIPTION,
    )
    gh_result = render_and_qa_job(gh_job_id, cfg, store, generate_docx=False)
    assert gh_result["qa_passed"] is True, gh_result["errors"]
    gh_app = store.get_application_for_job(gh_job_id)
    assert gh_app is not None
    assert gh_app["adapter_name"] == "greenhouse"
    assert gh_app["idempotency_key"] == f"app:job:{gh_job_id}"

    # Re-render and a changed profile version both reuse the same app rows.
    rerender = render_and_qa_job(mail_job_id, cfg, store, generate_docx=False)
    assert rerender["application_id"] == mail_app["id"]

    profile_updated = make_profile(city="Melbourne")
    cfg_updated = make_runtime_config(tmp_path, profile_updated)
    assert cfg_updated.profile_version != cfg.profile_version
    rerender_updated = render_and_qa_job(gh_job_id, cfg_updated, store, generate_docx=False)
    assert rerender_updated["qa_passed"] is True, rerender_updated["errors"]
    assert rerender_updated["application_id"] == gh_app["id"]

    with store.read_conn() as conn:
        rows = conn.execute(
            "SELECT job_id, COUNT(*) AS c FROM applications GROUP BY job_id"
        ).fetchall()
        counts = {int(row["job_id"]): int(row["c"]) for row in rows}
    assert counts[mail_job_id] == 1
    assert counts[gh_job_id] == 1

    # Submitted application must never be overwritten by a re-render.
    store.update_application(gh_app["id"], status="submitted")
    blocked = render_and_qa_job(gh_job_id, cfg_updated, store, generate_docx=False)
    assert blocked["ok"] is False
    assert blocked["error"] == "application_already_submitted"
    assert store.get_application_for_job(gh_job_id)["status"] == "submitted"


def test_pipeline_draft_only_sets_draft_ready(tmp_path: Path) -> None:
    profile = make_profile()
    cfg = make_runtime_config(tmp_path, profile, autonomy="draft_only")
    store = JobStore(cfg.db_path)
    job_id = insert_job(
        store,
        key="job-draft",
        title="Data Operations Assistant",
        company="Draft Co",
        description=JOB_DESCRIPTION,
    )
    result = render_and_qa_job(job_id, cfg, store, generate_docx=False)
    assert result["qa_passed"] is True, result["errors"]
    assert result["state"] == "draft_ready"
    assert store.get_job(job_id)["pipeline_state"] == "draft_ready"
    app_row = store.get_application_for_job(job_id)
    assert app_row is not None
    assert app_row["status"] == "draft"
    assert app_row["docx_document_id"] is None
    assert "cv_docx" not in result["documents"]
    unsent = store.fetch_unsent_outbox(limit=10)
    assert unsent and unsent[0]["severity"] == "info"
    assert result["outreach_id"] is not None


def test_pipeline_qa_failure_blocks_approval_and_outreach(tmp_path: Path) -> None:
    profile = make_profile()
    cfg = make_runtime_config(tmp_path, profile)
    store = JobStore(cfg.db_path)
    job_id = insert_job(
        store,
        key="job-bad-plan",
        title="Junior Data Analyst",
        company="Bad Metric Co",
        description=JOB_DESCRIPTION,
    )
    good_plan = build_deterministic_tailoring_plan(
        {"id": job_id, "title": "Junior Data Analyst", "company": "Bad Metric Co", "description_md": JOB_DESCRIPTION},
        profile,
    )
    bad_data = good_plan.model_dump()
    bad_data["experience"][0]["bullets"][0]["text"] = (
        "Cleaned weekly spreadsheets across 1,200+ records in Excel, cutting turnaround time by 99%."
    )
    bad_plan = TailoringPlan.model_validate(bad_data)

    result = render_and_qa_job(job_id, cfg, store, plan=bad_plan, generate_docx=True)
    assert result["qa_passed"] is False
    assert result["state"] == "qa_failed"
    assert result["plan_source"] == "provided"
    assert any("99%" in e for e in result["errors"])
    assert store.get_job(job_id)["pipeline_state"] == "qa_failed"
    assert store.get_job(job_id)["failure_class"] == "qa_failed"
    app_row = store.get_application_for_job(job_id)
    assert app_row is not None
    assert app_row["status"] == "failed"
    assert result["outreach_id"] is None
    with store.read_conn() as conn:
        outreach_count = conn.execute(
            "SELECT COUNT(*) AS c FROM outreach WHERE job_id = ?", (job_id,)
        ).fetchone()["c"]
    assert outreach_count == 0
    unsent = store.fetch_unsent_outbox(limit=10)
    assert len(unsent) == 1
    assert unsent[0]["severity"] == "error"
    assert "QA failed" in unsent[0]["title"]
    # Claim verification check present and failed in stored QA report
    assert result["qa_report"]["passed"] is False
    assert any(
        c["name"] == "claim_verification" and c["passed"] is False
        for c in result["qa_report"]["checks"]
    )


def test_pipeline_with_pdf_renderer_creates_pdf_documents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = make_profile()
    cfg = make_runtime_config(tmp_path, profile)
    store = JobStore(cfg.db_path)
    job_id = insert_job(
        store,
        key="job-pdf",
        title="Junior Data Analyst",
        company="PDF Co",
        description=JOB_DESCRIPTION,
    )

    def fake_render(html_path: Path, pdf_path: Path, cfg_arg: RuntimeConfig, *, page_format: str = "A4"):
        write_pdf(
            pdf_path,
            [
                [
                    profile.name,
                    f"{profile.email} | {profile.phone}",
                    "SUMMARY",
                    "Commerce student building SQL, Python and Power BI reporting workflows.",
                    "EXPERIENCE",
                    "Dear Hiring Team,",
                ]
            ],
        )
        return (True, "fake-chromium")

    monkeypatch.setattr(renderer_chromium, "render_html_to_pdf", fake_render)
    result = render_and_qa_job(job_id, cfg, store, generate_docx=True)
    assert result["qa_passed"] is True, result["errors"]
    assert result["pdf_rendered"] is True
    assert result["pdf_status"]["cv"] == {"ok": True, "reason": "fake-chromium"}
    assert result["qa_report"]["cv_pages"] == 1
    assert result["qa_report"]["cover_pages"] == 1
    assert "cv_pdf" in result["documents"]
    assert "cover_pdf" in result["documents"]
    assert Path(result["paths"]["cv_pdf"]).exists()
    assert Path(result["paths"]["cover_pdf"]).exists()
    app_row = store.get_application_for_job(job_id)
    assert app_row is not None
    assert app_row["cv_document_id"] == result["documents"]["cv_pdf"]
    assert app_row["cover_document_id"] == result["documents"]["cover_pdf"]
    assert result["state"] == "awaiting_approval"
