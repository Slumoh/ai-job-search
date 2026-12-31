"""Tier 3 human apply-pack builder for Workday, SEEK, LinkedIn, and custom portals.

Writes a crisp Markdown apply pack with the direct apply URL, fit/worth-it
summary, exact CV/Cover Letter artifact paths, copy-ready factual screening
answers, honest gaps, and a tailored ~90-word hiring-manager outreach draft.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from jobsearch.config import RuntimeConfig
from jobsearch.db.store import JobStore
from jobsearch.models import CandidateProfile, SubmissionTier
from jobsearch.submit.adapters.base import (
    STANDARD_FIELD_DEFINITIONS,
    AdapterResult,
    SubmissionAdapter,
    _parse_json_dict,
)
from jobsearch.submit.answer_bank import resolve_form_fields


def _slug(value: str, fallback: str = "role") -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(value or "").lower()).strip("-")
    return slug[:60] or fallback


def _safe_float(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        return float(value)
    except Exception:
        return None


def _latest_eval_dict(store: JobStore, job_id: int) -> dict[str, Any]:
    try:
        row = store.get_latest_evaluation(job_id)
    except Exception:
        row = None
    if not row:
        return {}
    result = dict(row)
    scores_raw = result.get("scores_json")
    if isinstance(scores_raw, str) and scores_raw.strip():
        try:
            scores = json.loads(scores_raw)
            if isinstance(scores, dict):
                result["scores"] = scores
        except Exception:
            pass
    return result


def _latest_documents(store: JobStore, job_id: int) -> dict[str, str]:
    docs: dict[str, str] = {}
    for kind in ("cv_pdf", "cv_docx", "cover_pdf", "cover_docx"):
        try:
            row = store.get_latest_document(job_id, kind)
        except Exception:
            row = None
        if row and row.get("file_path"):
            docs[kind] = str(row["file_path"])
    return docs


def _generate_outreach_draft(profile: CandidateProfile, job: dict[str, Any]) -> str:
    company = str(job.get("company") or "your team").strip()
    title = str(job.get("title") or "the role").strip()
    headline = str(profile.headline or "").strip()
    if not headline:
        degree = profile.education[0].degree if profile.education else "a strong analytical background"
        headline = degree

    skills_flat: list[str] = []
    for values in profile.skills.values():
        for item in values:
            cleaned = re.sub(r"\s*\([^)]*\)", "", str(item)).strip()
            if cleaned and cleaned not in skills_flat:
                skills_flat.append(cleaned)
    top_skills = ", ".join(skills_flat[:3]) if skills_flat else "data analysis and reporting"

    evidence = ""
    for exp in profile.experience:
        if exp.bullets:
            evidence = str(exp.bullets[0].text).strip()
            break
    if not evidence:
        for proj in profile.projects:
            if proj.bullets:
                evidence = str(proj.bullets[0].text).strip()
                break
    if not evidence:
        evidence = f"I focus on delivering accurate, practical results in {top_skills}."

    notice = str(profile.answer_bank.notice_period or "short notice").strip()
    text = (
        f"Hi {company} team,\n\n"
        f"I'm {profile.name}, {headline}. I'm excited about the {title} role at {company} "
        f"and believe my background in {top_skills} aligns closely with the work. "
        f"{evidence} I am available {notice} and would welcome a brief conversation about "
        f"how I can contribute to your team.\n\n"
        f"Best regards,\n"
        f"{profile.name}\n"
        f"{profile.email} | {profile.phone}"
    )
    # Normalize to a crisp ~90-word note while preserving all factual content.
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _screening_answer_lines(
    profile: CandidateProfile,
    tailoring_answers: dict[str, str],
) -> list[tuple[str, str]]:
    resolved, _unknown = resolve_form_fields(
        [dict(f) for f in STANDARD_FIELD_DEFINITIONS], profile, tailoring_answers
    )
    labels = {
        "first_name": "First name",
        "last_name": "Last name",
        "full_name": "Full name",
        "email": "Email",
        "phone": "Phone",
        "city": "City",
        "location": "Location",
        "linkedin": "LinkedIn",
        "github": "GitHub",
        "portfolio": "Portfolio",
        "work_authorization": "Work authorization",
        "sponsorship": "Requires sponsorship",
        "notice_period": "Notice period",
        "availability": "Availability",
        "salary_expectation": "Salary expectation",
        "willing_to_relocate": "Willing to relocate",
    }
    lines: list[tuple[str, str]] = []
    for key, label in labels.items():
        value = resolved.get(key)
        if value is not None and str(value).strip():
            lines.append((label, str(value)))
    for raw_key, raw_value in tailoring_answers.items():
        key = str(raw_key).strip()
        val = str(raw_value).strip()
        if not key or not val:
            continue
        # Keep additional tailored/custom screening answers (not duplicates).
        if any(val == existing for _lbl, existing in lines):
            continue
        if any(key == existing_key for existing_key in labels):
            continue
        lines.append((key.replace("_", " ").strip().title(), val))
    return lines


def build_apply_pack_markdown(
    cfg: RuntimeConfig,
    store: JobStore,
    job: dict[str, Any],
    application: dict[str, Any] | None = None,
    *,
    profile: CandidateProfile | None = None,
    answers: dict[str, str] | None = None,
    documents: dict[str, str] | None = None,
) -> str:
    profile = profile or cfg.load_profile()
    job_id = int(job.get("id") or 0)
    application = application or {}
    plan = _parse_json_dict(application.get("tailoring_plan_json"))
    merged_answers: dict[str, str] = {}
    for source in (
        plan.get("screening_answers") or {},
        _parse_json_dict(application.get("answers_json")),
        answers or {},
    ):
        if isinstance(source, dict):
            for k, v in source.items():
                if v is not None and str(v).strip():
                    merged_answers[str(k)] = str(v)

    eval_row = _latest_eval_dict(store, job_id)
    scores = eval_row.get("scores") if isinstance(eval_row.get("scores"), dict) else {}
    # Documents: latest store records overlaid with explicit application documents.
    doc_paths = _latest_documents(store, job_id)
    if documents:
        for kind, path in documents.items():
            if path:
                doc_paths[str(kind)] = str(path)

    apply_url = str(job.get("apply_url") or job.get("canonical_url") or "").strip()
    company = str(job.get("company") or "Unknown company")
    title = str(job.get("title") or "Role")

    fit_score = _safe_float(job.get("fit_score"))
    if fit_score is None:
        fit_score = _safe_float(eval_row.get("fit_score"))
    worth_it = _safe_float(job.get("worth_it_score"))
    if worth_it is None:
        worth_it = _safe_float(eval_row.get("worth_it_score"))
    verdict = job.get("fit_verdict") or eval_row.get("verdict") or "n/a"
    legitimacy = job.get("legitimacy_tier") or eval_row.get("legitimacy_tier") or "unknown"
    one_liner = scores.get("summary_one_liner") or ""

    honest_gaps: list[str] = []
    for raw in (
        scores.get("honest_gaps") or scores.get("gaps") or [],
        plan.get("needs_user_questions") or [],
    ):
        if isinstance(raw, list):
            for item in raw:
                text = str(item).strip()
                if text and text not in honest_gaps:
                    honest_gaps.append(text)
    if not honest_gaps:
        for item in job.get("gaps") if isinstance(job.get("gaps"), list) else []:
            text = str(item).strip()
            if text and text not in honest_gaps:
                honest_gaps.append(text)

    outreach = str(plan.get("outreach_note") or "").strip()
    if not outreach:
        outreach = _generate_outreach_draft(profile, job)

    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines: list[str] = [
        f"# Apply Pack — {company} — {title}",
        "",
        f"- **Generated:** {now}",
        f"- **Direct apply URL:** {apply_url or 'NOT AVAILABLE — verify manually'}",
        "- **Submission tier:** Tier 3 — Manual apply (human action required)",
        "",
        "## Fit & Worth-It Summary",
        f"- **Fit score:** {f'{fit_score:.1f}/100' if fit_score is not None else 'n/a'}",
        f"- **Worth-it score:** {f'{worth_it:.1f}/100' if worth_it is not None else 'n/a'}",
        f"- **Verdict:** {verdict}",
        f"- **Legitimacy tier:** {legitimacy}",
    ]
    if one_liner:
        lines.append(f"- **Summary:** {one_liner}")
    strengths = scores.get("strengths") if isinstance(scores.get("strengths"), list) else []
    if strengths:
        lines.append("- **Strengths:** " + "; ".join(str(s) for s in strengths[:5]))

    lines.extend(["", "## Files to Upload / Attach"])
    file_specs = [
        ("CV (PDF)", "cv_pdf"),
        ("CV (DOCX)", "cv_docx"),
        ("Cover Letter (PDF)", "cover_pdf"),
        ("Cover Letter (DOCX)", "cover_docx"),
    ]
    for label, kind in file_specs:
        path = doc_paths.get(kind)
        lines.append(f"- **{label}:** {path if path else 'NOT GENERATED — check artifacts'}")

    lines.extend(["", "## Copy-Ready Factual Screening Answers"])
    for label, value in _screening_answer_lines(profile, merged_answers):
        lines.append(f"- **{label}:** {value}")

    lines.extend(["", "## Honest Gaps & Human Review Notes"])
    if honest_gaps:
        for gap in honest_gaps:
            lines.append(f"- {gap}")
    else:
        lines.append("- No major gaps flagged; still verify role requirements before applying.")
    lines.append(
        "- Do not answer legal, clearance, EEO, or demographic questions without your own review."
    )

    lines.extend(
        [
            "",
            "## Tailored 90-Word Hiring-Manager Outreach Draft",
            "",
            outreach,
            "",
            f"_(Word count: {len(outreach.split())})_",
            "",
        ]
    )
    return "\n".join(lines)


def write_apply_pack(
    cfg: RuntimeConfig,
    store: JobStore,
    job: dict[str, Any],
    application: dict[str, Any] | None = None,
    *,
    profile: CandidateProfile | None = None,
    answers: dict[str, str] | None = None,
    documents: dict[str, str] | None = None,
    destination: Path | str | None = None,
) -> Path:
    content = build_apply_pack_markdown(
        cfg,
        store,
        job,
        application,
        profile=profile,
        answers=answers,
        documents=documents,
    )
    if destination is not None:
        path = Path(destination)
    else:
        job_id = int(job.get("id") or 0)
        company_slug = _slug(str(job.get("company") or ""), "company")
        path = (
            Path(cfg.artifacts_dir)
            / "apply_packs"
            / f"apply_pack_{job_id}_{company_slug}.md"
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")

    if job.get("id"):
        try:
            digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
            store.insert_document(
                job_id=int(job["id"]),
                kind="apply_pack",
                content_hash=digest,
                file_path=str(path),
                template_name="apply_pack",
                application_id=int(application["id"]) if application and application.get("id") else None,
            )
        except Exception:
            pass
    return path


class HumanPackAdapter(SubmissionAdapter):
    adapter_name = "human_pack"
    submission_tier = SubmissionTier.TIER3_HUMAN_PACK

    def run(
        self,
        job: dict[str, Any],
        application: dict[str, Any] | None = None,
        *,
        answers: dict[str, str] | None = None,
        documents: dict[str, str] | None = None,
    ) -> AdapterResult:
        if application is None and job.get("id"):
            try:
                application = self.store.get_application_for_job(int(job["id"]))
            except Exception:
                application = None
        path = write_apply_pack(
            self.cfg,
            self.store,
            job,
            application,
            profile=self.profile,
            answers=answers,
            documents=documents,
        )
        plan = _parse_json_dict((application or {}).get("tailoring_plan_json"))
        questions = plan.get("needs_user_questions")
        unknown_questions = [str(q) for q in questions] if isinstance(questions, list) else []
        return AdapterResult(
            status="needs_user",
            apply_pack_path=str(path),
            unknown_questions=unknown_questions,
            notes=(
                "Tier 3 apply pack generated. Manual submission required; "
                "no automated submission was attempted."
            ),
        )


# Convenient aliases for callers/tests.
build_human_pack = write_apply_pack
build_apply_pack = write_apply_pack


__all__ = [
    "HumanPackAdapter",
    "build_apply_pack_markdown",
    "write_apply_pack",
    "build_human_pack",
    "build_apply_pack",
]
