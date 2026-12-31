"""End-to-end tailor/render/QA pipeline step writing artifacts + DB records."""

from __future__ import annotations

import hashlib
import json
import tempfile
from pathlib import Path
from typing import Any

from jobsearch.config import RuntimeConfig
from jobsearch.db.store import JobStore
from jobsearch.models import (
    ApplicationStatus,
    AutonomyMode,
    PipelineState,
    QACheckItem,
    QAReport,
    TailoringPlan,
)
from jobsearch.tailor import renderer_chromium, renderer_docx
from jobsearch.tailor.claims import verify_tailoring_plan
from jobsearch.tailor.compose import (
    _normalize_evaluation,
    build_deterministic_tailoring_plan,
    build_hiring_manager_outreach_note,
    clean_text,
    render_html_documents,
)
from jobsearch.tailor.outreach_helper import (
    OPT_OUT_LINE,
    build_compliant_outreach_draft,
    build_contact_discovery_pack,
    extract_ad_contacts,
)
from jobsearch.tailor.qa import run_document_qa

_PROTECTED_APPLICATION_STATUSES = {
    ApplicationStatus.SUBMITTED.value,
    ApplicationStatus.SUBMITTING.value,
    ApplicationStatus.OUTCOME_UNKNOWN.value,
    ApplicationStatus.INTERVIEW.value,
    ApplicationStatus.OFFER.value,
}


def _fallback_select_adapter(job: dict[str, Any]) -> str:
    apply_url = str(job.get("apply_url") or "").strip().lower()
    canonical_url = str(job.get("canonical_url") or "").strip().lower()
    if apply_url.startswith("mailto:") or "mailto:" in apply_url:
        return "direct_email"
    ats_vendor = str(job.get("ats_vendor") or "").strip().lower()
    urls = f"{apply_url} {canonical_url}"
    if "greenhouse" in ats_vendor or "greenhouse.io" in urls or "grnhse.com" in urls:
        return "greenhouse"
    if "lever" in ats_vendor or "lever.co" in urls:
        return "lever"
    if "ashby" in ats_vendor or "ashbyhq.com" in urls:
        return "ashby"
    return "human_pack"


try:
    from jobsearch.submit.adapters.base import select_adapter
except Exception:  # pragma: no cover - defensive fallback for partial installs

    def select_adapter(job: dict[str, Any]) -> str:
        return _fallback_select_adapter(job)


def _resolve_adapter_name(job: dict[str, Any]) -> str:
    try:
        adapter = str(select_adapter(job) or "").strip()
    except Exception:
        adapter = ""
    return adapter or _fallback_select_adapter(job)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_content_addressed(
    directory: Path, stem: str, suffix: str, data: bytes
) -> tuple[Path, str]:
    digest = _sha256_bytes(data)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{stem}_{digest[:12]}{suffix}"
    if not path.exists() or path.read_bytes() != data:
        path.write_bytes(data)
    return path, digest


def _load_plan(
    job: dict[str, Any],
    profile: Any,
    store: JobStore,
    *,
    plan: TailoringPlan | None,
) -> tuple[TailoringPlan, str]:
    if plan is not None:
        return plan, "provided"
    job_id = int(job["id"])
    stored_doc = store.get_latest_document(job_id, "tailor_plan")
    if stored_doc and stored_doc.get("file_path"):
        stored_path = Path(stored_doc["file_path"])
        if stored_path.exists():
            try:
                return (
                    TailoringPlan.model_validate_json(stored_path.read_text(encoding="utf-8")),
                    "stored",
                )
            except Exception:
                pass
    evaluation: dict[str, Any] | None = None
    eval_row = store.get_latest_evaluation(job_id)
    if eval_row:
        evaluation = _normalize_evaluation(eval_row)
    return build_deterministic_tailoring_plan(job, profile, evaluation), "deterministic"


def render_and_qa_job(
    job_id: int,
    cfg: RuntimeConfig,
    store: JobStore,
    *,
    plan: TailoringPlan | None = None,
    generate_docx: bool = True,
) -> dict[str, Any]:
    """Render CV/cover artifacts, run claims + mechanical QA, and persist state."""

    job = store.get_job(job_id)
    if job is None:
        raise ValueError(f"Job {job_id} not found")
    existing_app = store.get_application_for_job(job_id)
    if (
        existing_app is not None
        and str(existing_app.get("status") or "").strip().lower()
        in _PROTECTED_APPLICATION_STATUSES
    ):
        return {
            "ok": False,
            "error": "application_already_submitted",
            "job_id": job_id,
            "application_id": int(existing_app["id"]),
            "status": existing_app.get("status"),
        }
    profile = cfg.load_profile()
    plan, plan_source = _load_plan(job, profile, store, plan=plan)

    out_dir = Path(cfg.artifacts_dir) / f"job_{job_id}"
    out_dir.mkdir(parents=True, exist_ok=True)

    page_format = profile.page_format if profile.page_format in {"A4", "Letter"} else "A4"
    pdf_status: dict[str, dict[str, Any]] = {}
    render_warnings: list[str] = []
    paths: dict[str, Path] = {}
    hashes: dict[str, str] = {}
    pdf_paths: dict[str, Path] = {}
    docx_paths: dict[str, Path] = {}

    # Store plan JSON
    plan_bytes = plan.model_dump_json(indent=2).encode("utf-8")
    plan_path, plan_hash = _write_content_addressed(out_dir, "tailor_plan", ".json", plan_bytes)
    paths["tailor_plan"], hashes["tailor_plan"] = plan_path, plan_hash

    with tempfile.TemporaryDirectory(prefix="jobsearch_tailor_") as tmp:
        tmp_dir = Path(tmp)
        cv_html_tmp, cover_html_tmp = render_html_documents(plan, profile, job, tmp_dir)
        cv_html_bytes = cv_html_tmp.read_bytes()
        cover_html_bytes = cover_html_tmp.read_bytes()

        cv_html_path, cv_html_hash = _write_content_addressed(out_dir, "cv", ".html", cv_html_bytes)
        cover_html_path, cover_html_hash = _write_content_addressed(
            out_dir, "cover_letter", ".html", cover_html_bytes
        )
        paths["cv_html"], hashes["cv_html"] = cv_html_path, cv_html_hash
        paths["cover_html"], hashes["cover_html"] = cover_html_path, cover_html_hash

        # PDF rendering (Chromium via Playwright or CLI; graceful if unavailable)
        for kind, html_path in (("cv", cv_html_path), ("cover", cover_html_path)):
            tmp_pdf = tmp_dir / f"{kind}.pdf"
            ok, reason = renderer_chromium.render_html_to_pdf(
                html_path, tmp_pdf, cfg, page_format=page_format
            )
            pdf_status[kind] = {"ok": bool(ok), "reason": reason}
            if ok and tmp_pdf.exists() and tmp_pdf.stat().st_size > 0:
                pdf_bytes = tmp_pdf.read_bytes()
                stem = "cv" if kind == "cv" else "cover_letter"
                pdf_file, pdf_hash = _write_content_addressed(out_dir, stem, ".pdf", pdf_bytes)
                paths[f"{kind}_pdf"], hashes[f"{kind}_pdf"] = pdf_file, pdf_hash
                pdf_paths[kind] = pdf_file
            elif reason != "chromium_unavailable":
                render_warnings.append(f"{kind}_pdf_render_failed: {reason}")

        # DOCX companion rendering
        if generate_docx:
            cv_docx_tmp = tmp_dir / "cv.docx"
            cover_docx_tmp = tmp_dir / "cover_letter.docx"
            renderer_docx.render_cv_docx(plan, profile, cv_docx_tmp)
            renderer_docx.render_cover_docx(plan, profile, job, cover_docx_tmp)
            cv_docx_bytes = cv_docx_tmp.read_bytes()
            cover_docx_bytes = cover_docx_tmp.read_bytes()
            cv_docx_path, cv_docx_hash = _write_content_addressed(
                out_dir, "cv", ".docx", cv_docx_bytes
            )
            cover_docx_path, cover_docx_hash = _write_content_addressed(
                out_dir, "cover_letter", ".docx", cover_docx_bytes
            )
            paths["cv_docx"], hashes["cv_docx"] = cv_docx_path, cv_docx_hash
            paths["cover_docx"], hashes["cover_docx"] = cover_docx_path, cover_docx_hash
            docx_paths["cv"] = cv_docx_path
            docx_paths["cover"] = cover_docx_path

    # Claims verification + mechanical QA
    claims_ok, claim_errors, claim_warnings = verify_tailoring_plan(plan, profile, cfg.rubric)
    report: QAReport = run_document_qa(
        pdf_paths.get("cv"),
        cv_html_path,
        pdf_paths.get("cover"),
        cover_html_path,
        profile,
        job,
        cfg.rubric,
    )
    claim_check = QACheckItem(
        name="claim_verification",
        passed=claims_ok,
        detail=(
            "All tailored claims verified against profile evidence IDs and metrics"
            if claims_ok
            else "; ".join(claim_errors)
        ),
    )
    report.checks.insert(0, claim_check)
    if not claims_ok:
        report.passed = False
        merged_errors = list(claim_errors)
        for error in report.errors:
            if error not in merged_errors:
                merged_errors.append(error)
        report.errors = merged_errors
    report.passed = report.passed and all(check.passed for check in report.checks)
    for warning in list(claim_warnings) + render_warnings:
        if warning not in report.warnings:
            report.warnings.append(warning)

    # Determine target states
    autonomy = cfg.autonomy_mode
    if not report.passed:
        target_state = PipelineState.QA_FAILED
        app_status = ApplicationStatus.FAILED.value
    elif autonomy == AutonomyMode.DRAFT_ONLY:
        target_state = PipelineState.DRAFT_READY
        app_status = ApplicationStatus.DRAFT.value
    else:
        target_state = PipelineState.AWAITING_APPROVAL
        app_status = ApplicationStatus.AWAITING_APPROVAL.value

    # Application row (stable per-job idempotent key; reuse existing drafts)
    plan_dict = plan.model_dump(mode="json")
    submission_tier = str(job.get("submission_tier") or "tier3_human_pack")
    adapter_name = _resolve_adapter_name(job)
    idempotency_key = f"app:job:{job_id}"
    if existing_app is not None:
        app_id = int(existing_app["id"])
    else:
        app_id, _created = store.create_or_get_application(
            job_id=job_id,
            idempotency_key=idempotency_key,
            autonomy_mode=autonomy.value,
            submission_tier=submission_tier,
            adapter_name=adapter_name,
            status=app_status,
            tailoring_plan=plan_dict,
            answers=plan.screening_answers,
            policy_version=cfg.policy_version,
            profile_version=cfg.profile_version,
            rubric_version=cfg.rubric_version,
            template_version=plan.template_name,
        )

    # Document rows (reuse identical latest content for idempotent reruns)
    doc_ids: dict[str, int] = {}

    def register_document(kind: str, path: Path, digest: str, qa_ok: bool) -> int:
        latest = store.get_latest_document(job_id, kind)
        if (
            latest
            and latest.get("content_hash") == digest
            and latest.get("file_path") == str(path)
            and bool(latest.get("qa_passed")) == bool(qa_ok)
        ):
            doc_ids[kind] = int(latest["id"])
            return int(latest["id"])
        doc_id = store.insert_document(
            job_id=job_id,
            kind=kind,
            content_hash=digest,
            file_path=str(path),
            template_name=plan.template_name,
            application_id=app_id,
            qa_passed=qa_ok,
            qa_report=report.model_dump(),
        )
        doc_ids[kind] = doc_id
        return doc_id

    register_document("tailor_plan", plan_path, plan_hash, report.passed)
    register_document("cv_html", cv_html_path, cv_html_hash, report.passed)
    register_document("cover_html", cover_html_path, cover_html_hash, report.passed)
    if "cv_pdf" in paths:
        register_document("cv_pdf", paths["cv_pdf"], hashes["cv_pdf"], report.passed)
    if "cover_pdf" in paths:
        register_document("cover_pdf", paths["cover_pdf"], hashes["cover_pdf"], report.passed)
    if "cv_docx" in paths:
        register_document("cv_docx", paths["cv_docx"], hashes["cv_docx"], report.passed)
    if "cover_docx" in paths:
        register_document("cover_docx", paths["cover_docx"], hashes["cover_docx"], report.passed)

    cv_primary_doc = doc_ids.get("cv_pdf") or doc_ids.get("cv_html")
    cover_primary_doc = doc_ids.get("cover_pdf") or doc_ids.get("cover_html")
    update_fields: dict[str, Any] = {
        "cv_document_id": cv_primary_doc,
        "cover_document_id": cover_primary_doc,
        "docx_document_id": doc_ids.get("cv_docx"),
        "tailoring_plan_json": json.dumps(plan_dict, default=str),
        "answers_json": json.dumps(plan.screening_answers, default=str),
        "status": app_status,
        "autonomy_mode": autonomy.value,
        "submission_tier": submission_tier,
        "adapter_name": adapter_name,
        "template_version": plan.template_name,
        "policy_version": cfg.policy_version,
        "profile_version": cfg.profile_version,
        "rubric_version": cfg.rubric_version,
        "needs_user_reason": (
            None if report.passed else "; ".join(report.errors[:3])[:500]
        ),
        "result_json": json.dumps(
            {
                "qa_passed": report.passed,
                "qa_report": report.model_dump(),
                "pdf_status": pdf_status,
                "plan_source": plan_source,
            },
            default=str,
        ),
    }
    if (
        existing_app is not None
        and str(existing_app.get("idempotency_key") or "") != idempotency_key
    ):
        with store.read_conn() as conn:
            conflict = conn.execute(
                "SELECT id FROM applications WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
        if conflict is None or int(conflict["id"]) == app_id:
            update_fields["idempotency_key"] = idempotency_key
    store.update_application(app_id, **update_fields)

    # Outreach draft + Spam Act-compliant contact enrichment (only passing docs)
    outreach_id: int | None = None
    ad_contact: dict[str, Any] = {}
    contact_discovery: dict[str, Any] = {}
    outreach_draft: dict[str, Any] = {}
    outreach_blocked = False
    eligible_outreach = False
    manual_outreach_draft = False
    if report.passed:
        description_text = str(
            job.get("description_md")
            or job.get("description_text")
            or job.get("description")
            or ""
        )
        ad_contact = extract_ad_contacts(description_text)
        contact_discovery = build_contact_discovery_pack(job, profile)
        job_title = clean_text(job.get("title") or plan.target_title)
        company = clean_text(job.get("company") or "Company")
        outreach_blocked = bool(
            contact_discovery.get("outreach_blocked")
            or ad_contact.get("outreach_blocked")
            or str(contact_discovery.get("ad_contact_policy") or "") in {
                "apply_online_only",
                "do_not_contact",
                "no_agencies",
            }
        )
        sendable_contact = (
            contact_discovery.get("sendable_contact")
            if contact_discovery.get("sendable")
            else None
        )
        eligible_outreach = bool(
            contact_discovery.get("sendable")
            and isinstance(sendable_contact, dict)
            and clean_text(sendable_contact.get("email") or "")
            and not outreach_blocked
        )
        # When contacts were discovered but none are sendable, do NOT persist an
        # outreach row or recipient.  With no ad contacts at all, keep the
        # deterministic manual draft (recipient_contact=None) for human use.
        has_discovered_contacts = bool(contact_discovery.get("contacts"))
        manual_outreach_draft = bool(
            not outreach_blocked
            and not eligible_outreach
            and not has_discovered_contacts
        )

        proof_summary = ""
        if plan.projects:
            proj = next(
                (p for p in profile.projects if p.id == plan.projects[0].project_id), None
            )
            if proj is not None:
                proof_summary = clean_text(
                    proj.summary or (proj.bullets[0].text if proj.bullets else "")
                )

        if (eligible_outreach and isinstance(sendable_contact, dict)) or manual_outreach_draft:
            recipient_contact = (
                clean_text(sendable_contact.get("email") or "")
                if eligible_outreach and isinstance(sendable_contact, dict)
                else ""
            )
            ad_email = clean_text(ad_contact.get("contact_email") or "")
            contact_summary = contact_discovery.get("contact") or {}
            summary_email = clean_text(contact_summary.get("email") or "")
            recipient_name = None
            if recipient_contact and ad_email and ad_email.lower() == recipient_contact.lower():
                recipient_name = clean_text(ad_contact.get("contact_name") or "") or None
            if (
                recipient_contact
                and recipient_name is None
                and summary_email
                and summary_email.lower() == recipient_contact.lower()
            ):
                recipient_name = clean_text(contact_summary.get("name") or "") or None

            outreach_draft = build_compliant_outreach_draft(
                job,
                profile,
                proof_project_summary=proof_summary,
                recipient_name=recipient_name,
                touch=1,
            )
            # Prefer the compliant draft body (includes verified sender ID + opt-out);
            # keep the deterministic plan note as fallback if draft construction fails.
            outreach_body = outreach_draft.get(
                "body"
            ) or build_hiring_manager_outreach_note(plan, profile, job)
            if OPT_OUT_LINE not in outreach_body:
                outreach_body = f"{outreach_body.rstrip()}\n\n{OPT_OUT_LINE}"

            recipient_role = "hiring_manager"
            role_type = ""
            if recipient_contact and ad_email and ad_email.lower() == recipient_contact.lower():
                role_type = str(ad_contact.get("contact_role_type") or "")
            elif (
                recipient_contact
                and summary_email
                and summary_email.lower() == recipient_contact.lower()
            ):
                role_type = str(contact_summary.get("role_type") or "")
            elif recipient_contact:
                role_type = str(ad_contact.get("contact_role_type") or "")
            if role_type in {
                "named_in_ad",
                "hiring_manager",
                "recruiter",
                "team_lead",
                "alumni",
            }:
                recipient_role = role_type
            outreach_id = store.create_outreach(
                job_id=job_id,
                application_id=app_id,
                body=outreach_body,
                subject=str(
                    outreach_draft.get("subject")
                    or f"Application for {job_title} at {company}"
                ),
                channel="email",
                recipient_role=recipient_role,
                recipient_name=recipient_name,
                recipient_contact=recipient_contact or None,
                idempotency_key=f"outreach:{job_id}:{app_id}",
            )

    # Outbox notification
    job_title = clean_text(job.get("title") or plan.target_title)
    company = clean_text(job.get("company") or "Company")
    if report.passed:
        if target_state == PipelineState.AWAITING_APPROVAL:
            severity = "approval"
            title = f"Ready for approval: {job_title} at {company}"
        else:
            severity = "info"
            title = f"Draft ready: {job_title} at {company}"
        pages_note = (
            f"CV {report.cv_pages}p / cover {report.cover_pages}p"
            if report.cv_pages is not None and report.cover_pages is not None
            else "HTML + DOCX ready (PDF renderer unavailable)"
        )
        body_bits = [
            f"{job_title} at {company} passed evidence + mechanical QA.",
            f"{pages_note}; keyword coverage {report.keyword_coverage_pct}%.",
        ]
        if report.honest_missing_keywords:
            body_bits.append(
                "Honest gaps: " + ", ".join(report.honest_missing_keywords[:8]) + "."
            )
        if outreach_blocked:
            blocked_policy = str(
                contact_discovery.get("ad_contact_policy")
                or ad_contact.get("ad_contact_policy")
                or ""
            )
            blocked_reason = str(
                ad_contact.get("outreach_block_reason")
                or blocked_policy
                or "do not contact."
            )
            if blocked_policy and blocked_policy not in blocked_reason:
                blocked_reason += f" (policy: {blocked_policy})"
            body_bits.append("Outreach blocked by ad policy: " + blocked_reason)
        else:
            if outreach_id is not None:
                body_bits.append("Hiring-manager outreach draft saved.")
            elif contact_discovery:
                body_bits.append(
                    "No sendable published ad contact found; use manual contact discovery only."
                )
            if eligible_outreach and (
                ad_contact.get("contact_name") or ad_contact.get("contact_email")
            ):
                contact_parts = []
                if ad_contact.get("contact_name"):
                    contact_parts.append(str(ad_contact["contact_name"]))
                if ad_contact.get("contact_email"):
                    status = ad_contact.get("contact_email_status") or "unverified"
                    contact_parts.append(
                        f"<{ad_contact['contact_email']}> ({status})"
                    )
                if ad_contact.get("contact_title"):
                    contact_parts.append(f"[{ad_contact['contact_title']}]")
                body_bits.append(
                    "Ad contact: "
                    + " ".join(contact_parts)
                    + f"; ad policy: {ad_contact.get('ad_contact_policy', 'unknown')}."
                )
            elif ad_contact.get("ad_contact_policy") not in (None, "unknown"):
                body_bits.append(
                    f"Ad contact policy: {ad_contact.get('ad_contact_policy')}."
                )
            if contact_discovery:
                links = contact_discovery.get("links") or {}
                body_bits.append(
                    "Contact discovery (manual only; no scraping): "
                    f"Alumni X-ray: {links.get('xray_alumni', '')} | "
                    f"Hiring manager X-ray: {links.get('xray_hiring_manager', '')} | "
                    f"Recruiter X-ray: {links.get('xray_recruiter', '')} | "
                    f"LinkedIn query: {links.get('linkedin_manual_query', '')} | "
                    f"Open LinkedIn: {links.get('open_linkedin', 'https://www.linkedin.com/')}"
                )
                if eligible_outreach and contact_discovery.get("blocked_reasons"):
                    body_bits.append(
                        "Blocked emails: "
                        + "; ".join(contact_discovery["blocked_reasons"][:4])
                        + "."
                    )
        if target_state == PipelineState.AWAITING_APPROVAL:
            body_bits.append("Reply approve to proceed or edit before submitting.")
        body = " ".join(body_bits)
        attachments = [
            str(p)
            for p in [
                paths.get("cv_pdf") or paths.get("cv_html"),
                paths.get("cover_pdf") or paths.get("cover_html"),
                paths.get("cv_docx"),
            ]
            if p
        ]
    else:
        severity = "error"
        title = f"QA failed: {job_title} at {company}"
        error_text = "; ".join(report.errors[:5]) or "QA failed"
        body = f"QA failed for {job_title} at {company}. {error_text}"[:900]
        attachments = [str(paths.get("cv_html"))] if paths.get("cv_html") else []

    outbox_id = store.enqueue_outbox(
        dedupe_key=f"tailor:{job_id}:{cfg.profile_version}:{plan.template_name}:{target_state.value}",
        channel=cfg.delivery_channel,
        severity=severity,
        title=title,
        body=body,
        job_id=job_id,
        application_id=app_id,
        attachments=attachments,
    )

    # Job state transition
    store.update_job_fields(
        job_id,
        pipeline_state=target_state.value,
        autonomy_mode=autonomy.value,
        lease_owner=None,
        lease_expires_at=None,
        failure_class=None if report.passed else "qa_failed",
    )
    store.log_event(
        "tailor.completed" if report.passed else "tailor.qa_failed",
        job_id=job_id,
        application_id=app_id,
        actor="system",
        payload={
            "state": target_state.value,
            "qa_passed": report.passed,
            "plan_source": plan_source,
            "cv_pages": report.cv_pages,
            "cover_pages": report.cover_pages,
            "keyword_coverage_pct": report.keyword_coverage_pct,
            "document_ids": doc_ids,
            "pdf_status": pdf_status,
            "outreach_id": outreach_id,
            "ad_contact": {
                "contact_name": (
                    ad_contact.get("contact_name") if eligible_outreach else None
                ),
                "contact_email": (
                    ad_contact.get("contact_email") if eligible_outreach else None
                ),
                "contact_email_status": (
                    ad_contact.get("contact_email_status") if eligible_outreach else None
                ),
                "ad_contact_policy": ad_contact.get("ad_contact_policy"),
                "outreach_blocked": ad_contact.get("outreach_blocked"),
            }
            if ad_contact
            else {},
            "discovery_links": (contact_discovery.get("links") or {}) if contact_discovery else {},
            "errors": report.errors[:10],
            "warnings": report.warnings[:10],
        },
    )

    return {
        "job_id": job_id,
        "application_id": app_id,
        "artifact_dir": str(out_dir),
        "state": target_state.value,
        "pipeline_state": target_state.value,
        "passed": report.passed,
        "qa_passed": report.passed,
        "qa_report": report.model_dump(),
        "qa": report,
        "errors": report.errors,
        "warnings": report.warnings,
        "documents": doc_ids,
        "paths": {kind: str(path) for kind, path in paths.items()},
        "files": {kind: str(path) for kind, path in paths.items()},
        "pdf_status": pdf_status,
        "pdf_rendered": "cv_pdf" in paths,
        "outreach_id": outreach_id,
        "outbox_id": outbox_id,
        "plan_source": plan_source,
        "ad_contact": ad_contact,
        "contact_discovery": contact_discovery,
        "outreach_draft": outreach_draft,
    }
