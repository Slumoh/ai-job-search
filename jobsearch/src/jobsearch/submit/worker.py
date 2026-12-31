"""Staged-autonomy submission worker.

Respects the global kill switch, daily submission cap, company cooldown, and
Tier 1 dry-run mode. Routes approved applications to direct email, Tier 2 ATS
prefill adapters, or Tier 3 human apply packs, updating application + job state
atomically and enqueueing Hermes outbox notifications.
"""

from __future__ import annotations

import json
import re
from datetime import timedelta
from typing import Any

from jobsearch.config import RuntimeConfig
from jobsearch.db.store import JobStore, utcnow, utcnow_iso
from jobsearch.models import (
    ApplicationStatus,
    AutonomyMode,
    CandidateProfile,
    PipelineState,
    SubmissionTier,
)
from jobsearch.submit.adapters import (
    AdapterResult,
    AshbyAdapter,
    GreenhouseAdapter,
    HumanPackAdapter,
    LeverAdapter,
    select_adapter,
)
from jobsearch.submit.email_apply import (
    extract_mailto_address,
    send_email_application,
    submission_ineligibility_reason,
)

_WORKER_LEASE_OWNER = "submit_worker"
_WORKER_LEASE_SECONDS = 600


# ----------------------------------------------------------------------
# Small helpers
# ----------------------------------------------------------------------
def _parse_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            return {}
    return {}


def _merge_tailoring_answers(app: dict[str, Any], plan: dict[str, Any], answers: dict[str, Any] | None) -> dict[str, str]:
    merged: dict[str, str] = {}
    for source in (
        plan.get("screening_answers") if isinstance(plan.get("screening_answers"), dict) else {},
        _parse_json_dict(app.get("answers_json")),
        answers or {},
    ):
        if not isinstance(source, dict):
            continue
        for k, v in source.items():
            if v is None:
                continue
            if isinstance(v, (str, int, float, bool)) and str(v).strip():
                merged[str(k)] = str(v)
    return merged


def _company_norm(job: dict[str, Any]) -> str:
    raw = str(job.get("company_norm") or "").strip().lower()
    if raw:
        return raw
    return re.sub(r"[^a-z0-9]+", " ", str(job.get("company") or "").lower()).strip()


def _resolve_document_paths(store: JobStore, app: dict[str, Any], job_id: int) -> dict[str, str]:
    docs: dict[str, str] = {}
    id_fields = {
        "cv_pdf": "cv_document_id",
        "cv_docx": "docx_document_id",
        "cover_pdf": "cover_document_id",
        "cover_docx": None,
    }
    for kind in ("cv_pdf", "cv_docx", "cover_pdf", "cover_docx"):
        doc: dict[str, Any] | None = None
        id_field = id_fields.get(kind)
        if id_field and app.get(id_field):
            try:
                with store.read_conn() as conn:
                    row = conn.execute(
                        "SELECT * FROM documents WHERE id = ?", (int(app[id_field]),)
                    ).fetchone()
                if row:
                    doc = dict(row)
            except Exception:
                doc = None
        if doc is None and job_id:
            try:
                doc = store.get_latest_document(job_id, kind)
            except Exception:
                doc = None
        if doc and doc.get("file_path"):
            docs[kind] = str(doc["file_path"])
    return docs


def _enqueue_outbox(
    cfg: RuntimeConfig,
    store: JobStore,
    *,
    dedupe_key: str,
    severity: str,
    title: str,
    body: str,
    job_id: int | None = None,
    application_id: int | None = None,
    attachments: list[str] | None = None,
) -> bool:
    try:
        outbox_id = store.enqueue_outbox(
            dedupe_key=dedupe_key,
            channel=cfg.delivery_channel,
            severity=severity,
            title=title,
            body=body,
            job_id=job_id,
            application_id=application_id,
            attachments=attachments,
        )
        return outbox_id is not None
    except Exception:
        return False


def _log_event(
    store: JobStore,
    event_type: str,
    *,
    job_id: int | None = None,
    application_id: int | None = None,
    payload: dict[str, Any] | None = None,
) -> None:
    try:
        store.log_event(
            event_type,
            job_id=job_id,
            application_id=application_id,
            actor="submit_worker",
            payload=payload or {},
        )
    except Exception:
        pass


def _finalize(
    store: JobStore,
    app_id: int,
    job_id: int | None,
    app_fields: dict[str, Any],
    job_fields: dict[str, Any] | None = None,
) -> None:
    """Atomically update an application row and its job row in one transaction."""
    now = utcnow_iso()
    a_fields = dict(app_fields or {})
    if "lease_owner" not in a_fields:
        a_fields["lease_owner"] = None
    if "lease_expires_at" not in a_fields:
        a_fields["lease_expires_at"] = None
    a_fields["updated_at"] = now
    if isinstance(a_fields.get("result_json"), (dict, list)):
        a_fields["result_json"] = json.dumps(
            a_fields["result_json"], ensure_ascii=False, sort_keys=True, default=str
        )

    j_fields = dict(job_fields or {})
    if j_fields:
        j_fields["updated_at"] = now

    with store.write_tx() as conn:
        if a_fields:
            cols = ", ".join(f"{k} = ?" for k in a_fields)
            conn.execute(
                f"UPDATE applications SET {cols} WHERE id = ?",
                [*a_fields.values(), app_id],
            )
        if job_id and j_fields:
            cols = ", ".join(f"{k} = ?" for k in j_fields)
            conn.execute(
                f"UPDATE jobs SET {cols} WHERE id = ?",
                [*j_fields.values(), job_id],
            )


def _release_lease(store: JobStore, app_id: int) -> None:
    try:
        store.update_application(app_id, lease_owner=None, lease_expires_at=None)
    except Exception:
        pass


def _claim_application(store: JobStore, app_id: int, expected_status: str) -> bool:
    now = utcnow()
    now_iso = now.replace(microsecond=0).isoformat()
    expires_iso = (now + timedelta(seconds=_WORKER_LEASE_SECONDS)).replace(microsecond=0).isoformat()
    with store.write_tx() as conn:
        cur = conn.execute(
            """
            UPDATE applications
            SET lease_owner = ?,
                lease_expires_at = ?,
                attempts = attempts + 1,
                updated_at = ?
            WHERE id = ?
              AND status = ?
              AND (lease_expires_at IS NULL OR lease_expires_at < ?)
            """,
            (_WORKER_LEASE_OWNER, expires_iso, now_iso, app_id, expected_status, now_iso),
        )
        return cur.rowcount == 1


def _safe_tier_eligible(
    cfg: RuntimeConfig,
    app: dict[str, Any],
    job: dict[str, Any] | None,
    autonomy: dict[str, Any],
) -> bool:
    if cfg.autonomy_mode != AutonomyMode.AUTO_APPLY_SAFE_TIER:
        return False
    if not bool(autonomy.get("enable_auto_apply_safe_tier", False)):
        return False
    allowlist = autonomy.get("safe_tier_allowlist")
    if not isinstance(allowlist, (list, tuple)) or not allowlist:
        allowlist = ["direct_email"]
    allowlist_norm = {str(x).strip().lower() for x in allowlist}
    adapter = str(app.get("adapter_name") or "").strip().lower()
    if not adapter and job:
        adapter = select_adapter(job)
    if adapter not in allowlist_norm:
        return False
    if job:
        legitimacy = str(job.get("legitimacy_tier") or "likely_legit").strip().lower()
        if legitimacy in {"caution", "suspicious", "scam_blocked"}:
            return False
        try:
            if int(job.get("scam_risk") or 0) >= 50:
                return False
        except Exception:
            pass
        try:
            if int(job.get("integrity_flagged") or 0) == 1:
                return False
        except Exception:
            pass
    return True


def _select_candidates(
    cfg: RuntimeConfig,
    store: JobStore,
    *,
    limit: int,
    autonomy: dict[str, Any],
) -> list[dict[str, Any]]:
    now_iso = utcnow_iso()
    candidates: list[dict[str, Any]] = []
    with store.read_conn() as conn:
        approved_rows = conn.execute(
            """
            SELECT * FROM applications
            WHERE status = 'approved'
              AND (lease_expires_at IS NULL OR lease_expires_at < ?)
            ORDER BY created_at ASC, id ASC
            LIMIT ?
            """,
            (now_iso, max(limit * 5, 20)),
        ).fetchall()
        candidates.extend(dict(r) for r in approved_rows)

        if cfg.autonomy_mode == AutonomyMode.AUTO_APPLY_SAFE_TIER and bool(
            autonomy.get("enable_auto_apply_safe_tier", False)
        ):
            awaiting_rows = conn.execute(
                """
                SELECT * FROM applications
                WHERE status = 'awaiting_approval'
                  AND (lease_expires_at IS NULL OR lease_expires_at < ?)
                ORDER BY created_at ASC, id ASC
                LIMIT ?
                """,
                (now_iso, max(limit * 5, 20)),
            ).fetchall()
            for row in awaiting_rows:
                app = dict(row)
                job = store.get_job(int(app["job_id"])) if app.get("job_id") is not None else None
                if _safe_tier_eligible(cfg, app, job, autonomy):
                    candidates.append(app)
    return candidates


def _email_body(
    profile: CandidateProfile,
    job: dict[str, Any],
    plan: dict[str, Any],
) -> str:
    salutation = str(plan.get("cover_letter_salutation") or "Dear Hiring Team,").strip()
    paragraphs: list[str] = []
    raw_paragraphs = plan.get("cover_letter_paragraphs")
    if isinstance(raw_paragraphs, list):
        for item in raw_paragraphs:
            if isinstance(item, dict) and item.get("text"):
                paragraphs.append(str(item["text"]).strip())
            elif isinstance(item, str) and item.strip():
                paragraphs.append(item.strip())
    if not paragraphs:
        lane = str(job.get("role_lane") or "")
        summary = ""
        if profile.summary_variants:
            summary = str(profile.summary_variants.get(lane) or next(iter(profile.summary_variants.values()), ""))
        if not summary:
            summary = str(profile.headline or "").strip()
        if summary:
            paragraphs.append(summary)
        paragraphs.append(
            f"I am writing to apply for the {job.get('title')} role at {job.get('company')}. "
            f"I am available {profile.answer_bank.notice_period} and would welcome the "
            "opportunity to discuss how my experience can contribute."
        )
    signature = [str(profile.name), f"{profile.email} | {profile.phone}"]
    if profile.linkedin_url:
        signature.append(str(profile.linkedin_url))
    return salutation + "\n\n" + "\n\n".join(paragraphs) + "\n\nSincerely,\n" + "\n".join(signature)


def _record_summary(summary: dict[str, Any], item: dict[str, Any]) -> None:
    summary["processed"] = int(summary.get("processed", 0)) + 1
    summary["results"].append(item)
    status = str(item.get("status") or "unknown")
    if status in summary and isinstance(summary[status], int):
        summary[status] += 1
    else:
        summary[status] = 1
    if item.get("outbox_enqueued"):
        summary["outbox_enqueued"] = int(summary.get("outbox_enqueued", 0)) + 1


# ----------------------------------------------------------------------
# Per-application routing
# ----------------------------------------------------------------------
def _process_application(
    cfg: RuntimeConfig,
    store: JobStore,
    profile: CandidateProfile,
    app: dict[str, Any],
    *,
    dry_run: bool,
    smtp_factory: Any,
    page_factory: Any,
    daily_cap: int,
    cooldown_days: int,
    auto_approved: bool,
) -> dict[str, Any]:
    app_id = int(app["id"])
    job_id = int(app["job_id"]) if app.get("job_id") is not None else None
    job = store.get_job(job_id) if job_id is not None else None
    if not job:
        _finalize(
            store,
            app_id,
            job_id,
            {
                "status": ApplicationStatus.FAILED.value,
                "needs_user_reason": "Job record missing for application.",
                "result_json": {"error": "job_not_found"},
            },
            {},
        )
        _log_event(store, "submission.failed", job_id=job_id, application_id=app_id, payload={"reason": "job_not_found"})
        return {
            "application_id": app_id,
            "job_id": job_id,
            "adapter": "unknown",
            "status": "failed",
            "reason": "job_not_found",
            "outbox_enqueued": False,
        }

    raw_adapter_name = str(app.get("adapter_name") or "").strip().lower()
    selected_adapter = select_adapter(job)
    adapter_name = raw_adapter_name
    if adapter_name in {"", "base"} or adapter_name not in {
        "direct_email",
        "greenhouse",
        "lever",
        "ashby",
        "human_pack",
    }:
        adapter_name = selected_adapter
    elif adapter_name == "human_pack" and selected_adapter in {
        "direct_email",
        "greenhouse",
        "lever",
        "ashby",
    }:
        adapter_name = selected_adapter
    if adapter_name != raw_adapter_name:
        try:
            store.update_application(app_id, adapter_name=adapter_name)
            app["adapter_name"] = adapter_name
        except Exception:
            pass

    plan = _parse_json_dict(app.get("tailoring_plan_json"))
    answers = _merge_tailoring_answers(app, plan, None)
    documents = _resolve_document_paths(store, app, job_id)
    company = str(job.get("company") or "Unknown company")
    title = str(job.get("title") or "Role")
    apply_url = str(job.get("apply_url") or job.get("canonical_url") or "")

    # Re-check job state/legitimacy immediately before any submission work.
    ineligible_reason = submission_ineligibility_reason(cfg, job)
    if ineligible_reason:
        result = {
            "adapter": adapter_name,
            "reason": ineligible_reason,
            "pipeline_state": job.get("pipeline_state"),
        }
        current_state = str(job.get("pipeline_state") or "").strip().lower()
        job_fields: dict[str, Any] = {}
        if current_state not in {"t0_rejected", "expired", "skipped", "error"}:
            job_fields = {
                "pipeline_state": PipelineState.SKIPPED.value,
                "failure_class": ineligible_reason,
            }
        _finalize(
            store,
            app_id,
            job_id,
            {
                "status": ApplicationStatus.SKIPPED.value,
                "needs_user_reason": None,
                "result_json": result,
            },
            job_fields,
        )
        _log_event(
            store,
            "submission.skipped",
            job_id=job_id,
            application_id=app_id,
            payload=result,
        )
        return {
            "application_id": app_id,
            "job_id": job_id,
            "adapter": adapter_name,
            "status": "skipped",
            "reason": ineligible_reason,
            "outbox_enqueued": False,
        }

    # Worker-level company cooldown guard.
    if cooldown_days > 0:
        company_norm = _company_norm(job)
        if company_norm:
            try:
                prior_company = store.count_company_applications_since(company_norm, days=cooldown_days)
            except Exception:
                prior_company = 0
            if prior_company > 0:
                result = {
                    "adapter": adapter_name,
                    "reason": "company_cooldown",
                    "prior_company_count": prior_company,
                }
                _finalize(
                    store,
                    app_id,
                    job_id,
                    {
                        "status": ApplicationStatus.SKIPPED.value,
                        "needs_user_reason": None,
                        "result_json": result,
                    },
                    {"pipeline_state": PipelineState.SKIPPED.value, "failure_class": "company_cooldown"},
                )
                _log_event(
                    store,
                    "submission.skipped",
                    job_id=job_id,
                    application_id=app_id,
                    payload=result,
                )
                return {
                    "application_id": app_id,
                    "job_id": job_id,
                    "adapter": adapter_name,
                    "status": "skipped",
                    "reason": "company_cooldown",
                    "outbox_enqueued": False,
                }

    # ------------------------------------------------------------------
    # Tier 1: direct email
    # ------------------------------------------------------------------
    if adapter_name == "direct_email":
        to_email = extract_mailto_address(job.get("apply_url"))
        if not to_email:
            to_email = extract_mailto_address(job.get("canonical_url"))
        if not to_email:
            reason = "No direct email address found in the job apply URL (mailto:)."
            _finalize(
                store,
                app_id,
                job_id,
                {
                    "status": ApplicationStatus.NEEDS_USER.value,
                    "needs_user_reason": reason,
                    "result_json": {"adapter": "direct_email", "reason": "missing_recipient"},
                },
                {
                    "pipeline_state": PipelineState.NEEDS_USER.value,
                    "submission_tier": SubmissionTier.TIER1_EMAIL.value,
                    "failure_class": "missing_recipient",
                },
            )
            enqueued = _enqueue_outbox(
                cfg,
                store,
                dedupe_key=f"email_missing_recipient:{app_id}",
                severity="action_required",
                title=f"Missing email recipient — {company} — {title}",
                body=(
                    f"No mailto: address found for {company} — {title}.\n"
                    f"Apply URL: {apply_url or 'n/a'}\n"
                    "Please add the correct recipient email or apply manually."
                ),
                job_id=job_id,
                application_id=app_id,
            )
            _log_event(store, "submission.needs_user", job_id=job_id, application_id=app_id, payload={"reason": "missing_recipient"})
            return {
                "application_id": app_id,
                "job_id": job_id,
                "adapter": "direct_email",
                "status": "needs_user",
                "reason": "missing_recipient",
                "outbox_enqueued": enqueued,
            }

        subject = str(plan.get("email_subject") or f"Application: {title} — {profile.name}").replace("\n", " ").strip()
        body = _email_body(profile, job, plan)
        attachment_list: list[Any] = []
        for kind in ("cv_pdf", "cv_docx", "cover_pdf", "cover_docx"):
            path = documents.get(kind)
            if path:
                # Let send_email_application validate missing files.
                attachment_list.append(path)
        email_result = send_email_application(
            cfg,
            store,
            app_id,
            to_email=to_email,
            subject=subject,
            body=body,
            attachments=attachment_list,  # type: ignore[arg-type]
            dry_run=dry_run,
            smtp_factory=smtp_factory,
        )
        email_status = str(email_result.get("status") or "failed")
        reason = email_result.get("reason")

        if email_status == "submitted":
            _finalize(
                store,
                app_id,
                job_id,
                {
                    "status": ApplicationStatus.SUBMITTED.value,
                    "submitted_at": email_result.get("submitted_at") or utcnow_iso(),
                    "confirmation_id": email_result.get("confirmation_id"),
                    "needs_user_reason": None,
                    "result_json": {"adapter": "direct_email", "email": email_result, "dry_run": False},
                },
                {
                    "pipeline_state": PipelineState.SUBMITTED.value,
                    "submission_tier": SubmissionTier.TIER1_EMAIL.value,
                    "failure_class": None,
                },
            )
            enqueued = _enqueue_outbox(
                cfg,
                store,
                dedupe_key=f"submitted:{app_id}",
                severity="info",
                title=f"Application sent — {company} — {title}",
                body=(
                    f"Email application sent to {to_email}.\n"
                    f"Subject: {subject}\n"
                    f"Confirmation: {email_result.get('confirmation_id') or email_result.get('message_id')}"
                ),
                job_id=job_id,
                application_id=app_id,
                attachments=list(email_result.get("attachments") or []),
            )
            _log_event(
                store,
                "submission.email.submitted",
                job_id=job_id,
                application_id=app_id,
                payload={"to": to_email, "message_id": email_result.get("message_id")},
            )
            return {
                "application_id": app_id,
                "job_id": job_id,
                "adapter": "direct_email",
                "status": "submitted",
                "confirmation_id": email_result.get("confirmation_id"),
                "outbox_enqueued": enqueued,
            }

        if email_status == "dry_run":
            _finalize(
                store,
                app_id,
                job_id,
                {
                    "status": ApplicationStatus.PREFILLED.value,
                    "needs_user_reason": None,
                    "result_json": {
                        "adapter": "direct_email",
                        "email": email_result,
                        "dry_run": True,
                        "dry_run_previewed": True,
                    },
                },
                {
                    "pipeline_state": PipelineState.NEEDS_USER.value,
                    "submission_tier": SubmissionTier.TIER1_EMAIL.value,
                    "failure_class": None,
                },
            )
            dry_attachments = list(email_result.get("attachments") or [])
            enqueued = _enqueue_outbox(
                cfg,
                store,
                dedupe_key=f"email_dry_run:{app_id}",
                severity="action_required",
                title=f"Dry-run email prepared (NOT sent) — {company} — {title}",
                body=(
                    f"Dry-run mode: simulated email to {to_email} without contacting SMTP.\n"
                    f"Subject: {subject}\n"
                    f"Attachments: {', '.join(str(x) for x in dry_attachments) if dry_attachments else 'none'}\n"
                    "Switch dry_run off and approve to send for real."
                ),
                job_id=job_id,
                application_id=app_id,
                attachments=dry_attachments,
            )
            _log_event(
                store,
                "submission.email.dry_run_prepared",
                job_id=job_id,
                application_id=app_id,
                payload={
                    "to": to_email,
                    "subject": subject,
                    "dry_run_previewed": True,
                },
            )
            return {
                "application_id": app_id,
                "job_id": job_id,
                "adapter": "direct_email",
                "status": "prefilled",
                "reason": "dry_run",
                "dry_run_previewed": True,
                "outbox_enqueued": enqueued,
            }

        if email_status == "outcome_unknown":
            needs_reason = (
                str(email_result.get("error") or "Email send outcome unknown.")
                + " Verify with the recipient manually; do NOT auto-retry."
            )
            _finalize(
                store,
                app_id,
                job_id,
                {
                    "status": ApplicationStatus.OUTCOME_UNKNOWN.value,
                    "needs_user_reason": needs_reason,
                    "result_json": {"adapter": "direct_email", "email": email_result},
                },
                {
                    "pipeline_state": PipelineState.NEEDS_USER.value,
                    "submission_tier": SubmissionTier.TIER1_EMAIL.value,
                    "failure_class": "outcome_unknown",
                },
            )
            enqueued = _enqueue_outbox(
                cfg,
                store,
                dedupe_key=f"outcome_unknown:{app_id}",
                severity="action_required",
                title=f"Email outcome unknown — {company} — {title}",
                body=(
                    f"Ambiguous send error for {to_email}: {email_result.get('error')}\n"
                    "Do NOT retry automatically; verify whether the email arrived, then resolve."
                ),
                job_id=job_id,
                application_id=app_id,
            )
            _log_event(
                store,
                "submission.outcome_unknown",
                job_id=job_id,
                application_id=app_id,
                payload={"error": email_result.get("error"), "to": to_email},
            )
            return {
                "application_id": app_id,
                "job_id": job_id,
                "adapter": "direct_email",
                "status": "outcome_unknown",
                "reason": "post_send_error",
                "outbox_enqueued": enqueued,
            }

        if email_status == "blocked" and reason in {"daily_cap", "paused"}:
            _release_lease(store, app_id)
            _log_event(
                store,
                "submission.worker.blocked",
                job_id=job_id,
                application_id=app_id,
                payload={"reason": reason},
            )
            return {
                "application_id": app_id,
                "job_id": job_id,
                "adapter": "direct_email",
                "status": "skipped",
                "reason": reason,
                "stop_worker": reason == "daily_cap",
                "outbox_enqueued": False,
            }

        if email_status == "blocked" and reason == "company_cooldown":
            _finalize(
                store,
                app_id,
                job_id,
                {
                    "status": ApplicationStatus.SKIPPED.value,
                    "needs_user_reason": None,
                    "result_json": {"adapter": "direct_email", "reason": reason, "detail": email_result.get("error")},
                },
                {"pipeline_state": PipelineState.SKIPPED.value, "failure_class": "company_cooldown"},
            )
            _log_event(store, "submission.skipped", job_id=job_id, application_id=app_id, payload={"reason": reason})
            return {
                "application_id": app_id,
                "job_id": job_id,
                "adapter": "direct_email",
                "status": "skipped",
                "reason": reason,
                "outbox_enqueued": False,
            }

        if email_status == "blocked" and reason in {"suppressed", "already_submitted", "not_approved"}:
            if reason == "already_submitted":
                _release_lease(store, app_id)
            else:
                _finalize(
                    store,
                    app_id,
                    job_id,
                    {
                        "status": ApplicationStatus.SKIPPED.value,
                        "needs_user_reason": None,
                        "result_json": {"adapter": "direct_email", "reason": reason, "detail": email_result.get("error")},
                    },
                    {"pipeline_state": PipelineState.SKIPPED.value, "failure_class": reason},
                )
            _log_event(store, "submission.skipped", job_id=job_id, application_id=app_id, payload={"reason": reason})
            return {
                "application_id": app_id,
                "job_id": job_id,
                "adapter": "direct_email",
                "status": "skipped",
                "reason": reason,
                "outbox_enqueued": False,
            }

        # Remaining blocked/failed outcomes need a human fix (profile placeholders,
        # missing attachments, SMTP config, invalid recipient, message build).
        needs_reason = str(email_result.get("error") or reason or "Email preflight failed.")
        blocked_status = "failed" if email_status == "failed" else "needs_user"
        _finalize(
            store,
            app_id,
            job_id,
            {
                "status": (
                    ApplicationStatus.FAILED.value
                    if blocked_status == "failed"
                    else ApplicationStatus.NEEDS_USER.value
                ),
                "needs_user_reason": needs_reason,
                "result_json": {"adapter": "direct_email", "reason": reason, "email": email_result},
            },
            {
                "pipeline_state": (
                    PipelineState.ERROR.value if blocked_status == "failed" else PipelineState.NEEDS_USER.value
                ),
                "failure_class": str(reason or blocked_status),
            },
        )
        enqueued = _enqueue_outbox(
            cfg,
            store,
            dedupe_key=f"email_blocked:{app_id}:{reason or blocked_status}",
            severity="action_required",
            title=f"Cannot send email application — {company} — {title}",
            body=f"Blocked for human resolution: {needs_reason}",
            job_id=job_id,
            application_id=app_id,
        )
        _log_event(
            store,
            "submission.needs_user",
            job_id=job_id,
            application_id=app_id,
            payload={"reason": reason, "error": needs_reason},
        )
        return {
            "application_id": app_id,
            "job_id": job_id,
            "adapter": "direct_email",
            "status": blocked_status,
            "reason": reason,
            "outbox_enqueued": enqueued,
        }

    # ------------------------------------------------------------------
    # Tier 2 & Tier 3 adapters
    # ------------------------------------------------------------------
    if adapter_name == "greenhouse":
        adapter: Any = GreenhouseAdapter(cfg, store, profile, dry_run=dry_run, page_factory=page_factory)
    elif adapter_name == "lever":
        adapter = LeverAdapter(cfg, store, profile, dry_run=dry_run, page_factory=page_factory)
    elif adapter_name == "ashby":
        adapter = AshbyAdapter(cfg, store, profile, dry_run=dry_run, page_factory=page_factory)
    else:
        adapter_name = "human_pack"
        adapter = HumanPackAdapter(cfg, store, profile, dry_run=dry_run, page_factory=page_factory)

    try:
        result: AdapterResult = adapter.run(
            job,
            app,
            answers=answers,
            documents=documents,
        )
    except Exception as exc:
        reason = f"Adapter error: {type(exc).__name__}: {exc}"
        _finalize(
            store,
            app_id,
            job_id,
            {
                "status": ApplicationStatus.NEEDS_USER.value,
                "needs_user_reason": reason,
                "result_json": {"adapter": adapter_name, "error": str(exc)},
            },
            {
                "pipeline_state": PipelineState.NEEDS_USER.value,
                "failure_class": "adapter_error",
            },
        )
        enqueued = _enqueue_outbox(
            cfg,
            store,
            dedupe_key=f"adapter_error:{app_id}:{adapter_name}",
            severity="action_required",
            title=f"Submission adapter error — {company} — {title}",
            body=reason,
            job_id=job_id,
            application_id=app_id,
        )
        return {
            "application_id": app_id,
            "job_id": job_id,
            "adapter": adapter_name,
            "status": "needs_user",
            "reason": "adapter_error",
            "outbox_enqueued": enqueued,
        }

    result_dict = result.as_dict()

    if result.status == "skipped":
        _finalize(
            store,
            app_id,
            job_id,
            {
                "status": ApplicationStatus.SKIPPED.value,
                "needs_user_reason": None,
                "result_json": result_dict,
            },
            {"pipeline_state": PipelineState.SKIPPED.value, "failure_class": "adapter_skipped"},
        )
        _log_event(store, "submission.skipped", job_id=job_id, application_id=app_id, payload={"adapter": adapter_name, "notes": result.notes})
        return {
            "application_id": app_id,
            "job_id": job_id,
            "adapter": adapter_name,
            "status": "skipped",
            "reason": result.notes,
            "outbox_enqueued": False,
        }

    if adapter_name == "human_pack":
        reason = "Apply pack ready — manual submission required."
        _finalize(
            store,
            app_id,
            job_id,
            {
                "status": ApplicationStatus.NEEDS_USER.value,
                "needs_user_reason": reason,
                "pre_submit_screenshot_path": result.pre_submit_screenshot,
                "post_submit_screenshot_path": result.post_submit_screenshot,
                "result_json": result_dict,
            },
            {
                "pipeline_state": PipelineState.NEEDS_USER.value,
                "submission_tier": SubmissionTier.TIER3_HUMAN_PACK.value,
                "failure_class": None,
            },
        )
        attachments = [result.apply_pack_path] if result.apply_pack_path else []
        enqueued = _enqueue_outbox(
            cfg,
            store,
            dedupe_key=f"apply_pack:{app_id}",
            severity="action_required",
            title=f"Apply pack ready — {company} — {title}",
            body=(
                f"Apply pack: {result.apply_pack_path or 'n/a'}\n"
                f"Direct apply URL: {apply_url or 'n/a'}\n"
                "Manual submission required (Tier 3). Review the pack for screening answers, "
                "honest gaps, and the 90-word outreach draft."
            ),
            job_id=job_id,
            application_id=app_id,
            attachments=attachments,
        )
        _log_event(
            store,
            "submission.apply_pack",
            job_id=job_id,
            application_id=app_id,
            payload={"adapter": adapter_name, "apply_pack_path": result.apply_pack_path},
        )
        return {
            "application_id": app_id,
            "job_id": job_id,
            "adapter": adapter_name,
            "status": "needs_user",
            "reason": "apply_pack_ready",
            "apply_pack_path": result.apply_pack_path,
            "outbox_enqueued": enqueued,
        }

    # Tier 2 handoff / blocker outcomes.
    if result.blockers or result.readback_mismatches or result.unknown_questions or result.status == "needs_user":
        blockers_text = "; ".join(
            f"{b.get('type')}: {b.get('reason')}" for b in result.blockers
        )
        mismatch_text = "; ".join(result.readback_mismatches)
        unknown_text = "; ".join(result.unknown_questions)
        reason_parts = [p for p in (blockers_text, mismatch_text, unknown_text) if p]
        needs_reason = (
            "Human action required: " + " | ".join(reason_parts)
            if reason_parts
            else (result.notes or "Human action required before submission.")
        )
        primary_failure = (
            str(result.blockers[0].get("type"))
            if result.blockers
            else ("readback_mismatch" if result.readback_mismatches else ("unknown_question" if result.unknown_questions else "needs_user"))
        )
        _finalize(
            store,
            app_id,
            job_id,
            {
                "status": ApplicationStatus.NEEDS_USER.value,
                "needs_user_reason": needs_reason,
                "pre_submit_screenshot_path": result.pre_submit_screenshot,
                "post_submit_screenshot_path": result.post_submit_screenshot,
                "result_json": result_dict,
            },
            {
                "pipeline_state": PipelineState.NEEDS_USER.value,
                "submission_tier": SubmissionTier.TIER2_ATS_PREFILL.value,
                "failure_class": primary_failure,
            },
        )
        body_lines = [needs_reason, f"Apply URL: {apply_url or 'n/a'}"]
        if result.pre_submit_screenshot:
            body_lines.append(f"Evidence screenshot: {result.pre_submit_screenshot}")
        if result.notes:
            body_lines.append(result.notes)
        body_lines.append(
            "Stopped and will NOT retry this job until a human resolves the issue."
            if result.blockers
            else "Review the prefilled form/corrections, then submit manually."
        )
        enqueued = _enqueue_outbox(
            cfg,
            store,
            dedupe_key=f"action_required:{app_id}:{primary_failure}",
            severity="action_required",
            title=f"Action required — {company} — {title}",
            body="\n".join(body_lines),
            job_id=job_id,
            application_id=app_id,
            attachments=[result.pre_submit_screenshot] if result.pre_submit_screenshot else [],
        )
        _log_event(
            store,
            "submission.needs_user",
            job_id=job_id,
            application_id=app_id,
            payload={
                "adapter": adapter_name,
                "failure": primary_failure,
                "blockers": result.blockers,
                "readback_mismatches": result.readback_mismatches,
                "unknown_questions": result.unknown_questions,
            },
        )
        return {
            "application_id": app_id,
            "job_id": job_id,
            "adapter": adapter_name,
            "status": "needs_user",
            "reason": primary_failure,
            "pre_submit_screenshot": result.pre_submit_screenshot,
            "readback_mismatches": result.readback_mismatches,
            "unknown_questions": result.unknown_questions,
            "blockers": result.blockers,
            "outbox_enqueued": enqueued,
        }

    # Clean prefill handoff.
    _finalize(
        store,
        app_id,
        job_id,
        {
            "status": ApplicationStatus.PREFILLED.value,
            "needs_user_reason": None,
            "pre_submit_screenshot_path": result.pre_submit_screenshot,
            "post_submit_screenshot_path": result.post_submit_screenshot,
            "result_json": result_dict,
        },
        {
            "pipeline_state": PipelineState.NEEDS_USER.value,
            "submission_tier": SubmissionTier.TIER2_ATS_PREFILL.value,
            "failure_class": None,
        },
    )
    body_lines = [
        "Application prefilled for human 1-click submit (no submit button was clicked).",
        f"Apply URL: {apply_url or 'n/a'}",
    ]
    if result.pre_submit_screenshot:
        body_lines.append(f"Evidence screenshot: {result.pre_submit_screenshot}")
    if result.notes:
        body_lines.append(result.notes)
    enqueued = _enqueue_outbox(
        cfg,
        store,
        dedupe_key=f"prefilled:{app_id}",
        severity="action_required",
        title=f"Prefilled — review & submit — {company} — {title}",
        body="\n".join(body_lines),
        job_id=job_id,
        application_id=app_id,
        attachments=[result.pre_submit_screenshot] if result.pre_submit_screenshot else [],
    )
    _log_event(
        store,
        "submission.prefilled",
        job_id=job_id,
        application_id=app_id,
        payload={
            "adapter": adapter_name,
            "pre_submit_screenshot": result.pre_submit_screenshot,
            "notes": result.notes,
        },
    )
    return {
        "application_id": app_id,
        "job_id": job_id,
        "adapter": adapter_name,
        "status": "prefilled",
        "pre_submit_screenshot": result.pre_submit_screenshot,
        "outbox_enqueued": enqueued,
    }


# ----------------------------------------------------------------------
# Public worker entrypoint
# ----------------------------------------------------------------------
def run_submission_worker(
    cfg: RuntimeConfig,
    store: JobStore,
    *,
    limit: int = 2,
    dry_run: bool | None = None,
    smtp_factory: Any = None,
    page_factory: Any = None,
) -> dict[str, Any]:
    """Process up to ``limit`` approved (or safe-tier auto-approved) applications."""
    autonomy = cfg.pipeline.get("autonomy", {}) or {}
    if dry_run is None:
        dry_run = bool(autonomy.get("dry_run", True))
    dry_run = bool(dry_run)

    summary: dict[str, Any] = {
        "processed": 0,
        "dry_run": dry_run,
        "paused": False,
        "results": [],
        "submitted": 0,
        "prefilled": 0,
        "needs_user": 0,
        "skipped": 0,
        "outcome_unknown": 0,
        "failed": 0,
        "outbox_enqueued": 0,
        "stopped_reason": None,
    }

    # Global kill switch.
    if store.is_paused():
        summary["paused"] = True
        summary["stopped_reason"] = "paused"
        _log_event(store, "submission.worker.paused", payload={"reason": "global kill switch"})
        return summary

    if limit <= 0:
        return summary

    try:
        profile = cfg.load_profile()
    except Exception as exc:
        summary["stopped_reason"] = f"profile_load_error: {exc}"
        return summary

    try:
        daily_cap = int(autonomy.get("daily_submission_cap", 8))
    except Exception:
        daily_cap = 8
    try:
        cooldown_days = int(autonomy.get("company_cooldown_days", 30))
    except Exception:
        cooldown_days = 30

    candidates = _select_candidates(cfg, store, limit=limit, autonomy=autonomy)

    for candidate in candidates:
        if summary["processed"] >= limit:
            break

        if store.is_paused():
            summary["paused"] = True
            summary["stopped_reason"] = "paused"
            _log_event(store, "submission.worker.paused", payload={"reason": "global kill switch mid-run"})
            break

        tz_name = str(cfg.pipeline.get("timezone", "UTC") or "UTC")
        if daily_cap >= 0 and store.count_submissions_today(tz_name=tz_name) >= daily_cap:
            summary["stopped_reason"] = "daily_cap"
            break

        expected_status = str(candidate.get("status") or "")
        if expected_status not in {"approved", "awaiting_approval"}:
            continue
        if not _claim_application(store, int(candidate["id"]), expected_status):
            continue

        app = store.get_application(int(candidate["id"])) or candidate
        auto_approved = expected_status == "awaiting_approval"
        if auto_approved:
            # Safe-tier eligibility was checked at selection time; record approval metadata.
            try:
                store.update_application(
                    int(app["id"]),
                    approved_at=utcnow_iso(),
                    approved_by="auto_apply_safe_tier",
                )
                app = store.get_application(int(app["id"])) or app
            except Exception:
                pass

        item = _process_application(
            cfg,
            store,
            profile,
            app,
            dry_run=dry_run,
            smtp_factory=smtp_factory,
            page_factory=page_factory,
            daily_cap=daily_cap,
            cooldown_days=cooldown_days,
            auto_approved=auto_approved,
        )
        item["adapter"] = item.get("adapter") or str(app.get("adapter_name") or "")
        item["dry_run"] = dry_run
        _record_summary(summary, item)

        if item.get("stop_worker"):
            summary["stopped_reason"] = item.get("reason") or "stopped"
            break
        if item.get("status") == "skipped" and item.get("reason") == "paused":
            summary["paused"] = True
            summary["stopped_reason"] = "paused"
            break

    return summary


__all__ = ["run_submission_worker"]
