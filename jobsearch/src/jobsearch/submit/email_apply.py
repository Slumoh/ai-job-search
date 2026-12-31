"""Tier 1 direct-email application sender with at-most-once safety guards.

Safety properties:
- Global kill switch (``store.is_paused()``) blocks all sends.
- Profile must be free of ``[YOUR_*]`` placeholders.
- Attachments must exist; recipient must not be suppressed.
- Daily submission cap and company cooldown are enforced.
- Atomic ``approved -> submitting`` transition plus status/event checks prevent
  double sends.
- Dry-run builds the full MIME message but never touches SMTP.
- Any exception after the send begins becomes ``outcome_unknown`` and is never
  automatically retried.
"""

from __future__ import annotations

import json
import mimetypes
import os
import re
import smtplib
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from jobsearch.config import RuntimeConfig
from jobsearch.db.store import JobStore, utcnow_iso

_EMAIL_RE = re.compile(r"^[^@\s<>\"']+@[^@\s<>\"']+\.[^@\s<>\"']+$")

_ALLOWED_PRE_SEND_STATUSES = {"approved", "queued", "prefilled", "awaiting_approval"}
_GUARDED_STATUSES = {"submitted", "submitting", "outcome_unknown"}
_INELIGIBLE_JOB_STATES = {"t0_rejected", "expired", "skipped", "error"}


def submission_ineligibility_reason(
    cfg: RuntimeConfig, job: dict[str, Any] | None
) -> str | None:
    """Re-check job state/legitimacy immediately before any outbound submission."""
    if not job:
        return None
    state = str(job.get("pipeline_state") or "").strip().lower()
    if state in _INELIGIBLE_JOB_STATES:
        return f"job_state_{state}"
    legitimacy = str(job.get("legitimacy_tier") or "").strip().lower()
    if legitimacy == "scam_blocked":
        return "scam_blocked"
    thresholds = (cfg.rubric or {}).get("thresholds", {}) or {}
    try:
        scam_hard_block = int(thresholds.get("scam_hard_block", 65))
    except Exception:
        scam_hard_block = 65
    try:
        scam_risk = int(job.get("scam_risk") or 0)
    except Exception:
        scam_risk = 0
    if scam_risk >= scam_hard_block:
        return "scam_risk_hard_block"
    return None


def extract_mailto_address(apply_url: str | None) -> str | None:
    """Extract the first valid recipient address from a ``mailto:`` URL."""
    if not apply_url or not isinstance(apply_url, str):
        return None
    raw = apply_url.strip()
    if not raw.lower().startswith("mailto:"):
        return None
    try:
        parsed = urlparse(raw)
        address_part = unquote(parsed.path or "")
    except Exception:
        return None
    address_part = address_part.split("?", 1)[0]
    for part in re.split(r"[,;]", address_part):
        candidate = part.strip()
        if candidate and _EMAIL_RE.match(candidate):
            return candidate
    return None


def _make_result(app_id: int, dry_run: bool, status: str, **fields: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "ok": status in {"dry_run", "submitted"},
        "status": status,
        "dry_run": bool(dry_run),
        "sent": status == "submitted",
        "confirmation_id": None,
        "message_id": None,
        "application_id": app_id,
        "to": None,
        "subject": None,
        "attachments": [],
        "reason": None,
        "error": None,
        "needs_user": status == "outcome_unknown",
    }
    base.update(fields)
    return base


def _block(
    store: JobStore,
    app: dict[str, Any] | None,
    app_id: int,
    dry_run: bool,
    reason: str,
    error: str,
    **extra: Any,
) -> dict[str, Any]:
    job_id = int(app["job_id"]) if app and app.get("job_id") is not None else None
    try:
        store.log_event(
            "submission.email.blocked",
            job_id=job_id,
            application_id=app_id if app else None,
            actor="submit",
            payload={"reason": reason, "error": error},
        )
    except Exception:
        pass
    return _make_result(app_id, dry_run, "blocked", reason=reason, error=error, **extra)


def _resolve_from_address(cfg: RuntimeConfig, profile: Any) -> str:
    email_cfg = cfg.pipeline.get("email_apply", {}) or {}
    env_name = str(email_cfg.get("from_address_env", "JOBSEARCH_FROM_EMAIL"))
    value = os.environ.get(env_name, "").strip()
    if value:
        return value
    return str(profile.email)


def _suppression_entries(cfg: RuntimeConfig, store: JobStore) -> list[str]:
    entries: list[str] = []
    for key in ("suppression_list", "suppressed_emails", "email_suppression_list"):
        try:
            val = store.get_kv(key)
        except Exception:
            continue
        if isinstance(val, (list, tuple)):
            entries.extend(str(x) for x in val)
        elif isinstance(val, str):
            entries.extend(x.strip() for x in val.split(",") if x.strip())
    for section_name in ("autonomy", "email_apply"):
        section = cfg.pipeline.get(section_name, {}) or {}
        for key in ("suppressed_emails", "suppression_list", "do_not_contact"):
            val = section.get(key)
            if isinstance(val, (list, tuple)):
                entries.extend(str(x) for x in val)
            elif isinstance(val, str):
                entries.extend(x.strip() for x in val.split(",") if x.strip())
    return [e.strip().lower() for e in entries if str(e).strip()]


def _is_suppressed(cfg: RuntimeConfig, store: JobStore, email: str) -> bool:
    email_l = email.strip().lower()
    if "@" not in email_l:
        return False
    domain = email_l.split("@", 1)[1]
    for entry in _suppression_entries(cfg, store):
        if not entry:
            continue
        if entry == email_l:
            return True
        if entry.startswith("@"):
            blocked_domain = entry[1:].strip()
            if blocked_domain and (domain == blocked_domain or domain.endswith("." + blocked_domain)):
                return True
        elif "@" not in entry:
            if domain == entry or domain.endswith("." + entry):
                return True
    return False


def _open_smtp(smtp_factory: Any, host: str, port: int) -> Any:
    if smtp_factory is not None:
        try:
            return smtp_factory(host, port)
        except TypeError:
            try:
                return smtp_factory(host=host, port=port)
            except TypeError:
                return smtp_factory()
    if port == 465:
        return smtplib.SMTP_SSL(host, port, timeout=30)
    return smtplib.SMTP(host, port, timeout=30)


def _call_if_present(obj: Any, name: str, *args: Any) -> Any:
    fn = getattr(obj, name, None)
    if callable(fn):
        return fn(*args)
    return None


def send_email_application(
    cfg: RuntimeConfig,
    store: JobStore,
    app_id: int,
    *,
    to_email: str,
    subject: str,
    body: str,
    attachments: list[Path],
    dry_run: bool = True,
    smtp_factory: Any = None,
) -> dict[str, Any]:
    """Validate and (unless ``dry_run``) send a Tier 1 email application."""
    app = store.get_application(app_id)
    if not app:
        return _make_result(
            app_id,
            dry_run,
            "blocked",
            reason="application_not_found",
            error=f"Application {app_id} not found.",
        )

    job_id = int(app["job_id"]) if app.get("job_id") is not None else None
    status_before = str(app.get("status") or "").lower()

    # 1. Global kill switch.
    if store.is_paused():
        return _block(
            store,
            app,
            app_id,
            dry_run,
            "paused",
            "Global kill switch is engaged (paused); email submission blocked.",
        )

    # 2. Idempotency / at-most-once guard: check status, submission markers, and audit events.
    if status_before in _GUARDED_STATUSES or app.get("submitted_at") or app.get("confirmation_id"):
        return _block(
            store,
            app,
            app_id,
            dry_run,
            "already_submitted",
            f"At-most-once guard: application status='{status_before}' or prior submission marker present.",
        )
    try:
        with store.read_conn() as conn:
            prior_event = conn.execute(
                """
                SELECT id FROM events
                WHERE application_id = ?
                  AND event_type IN ('submission.email.sent', 'submission.email.outcome_unknown')
                LIMIT 1
                """,
                (app_id,),
            ).fetchone()
    except Exception:
        prior_event = None
    if prior_event:
        return _block(
            store,
            app,
            app_id,
            dry_run,
            "already_submitted",
            "At-most-once guard: a prior email send or outcome-unknown audit event exists for this application.",
        )
    if status_before not in _ALLOWED_PRE_SEND_STATUSES:
        return _block(
            store,
            app,
            app_id,
            dry_run,
            "not_approved",
            f"Application status '{status_before}' is not eligible for email submission.",
        )

    # 3. Profile must be real (no placeholders).
    try:
        profile = cfg.load_profile()
    except Exception as exc:
        return _block(
            store,
            app,
            app_id,
            dry_run,
            "profile_invalid",
            f"Unable to load candidate profile: {exc}",
        )
    if profile.has_placeholders():
        return _block(
            store,
            app,
            app_id,
            dry_run,
            "profile_placeholders",
            "Candidate profile contains [YOUR_*] placeholders or example email; submission refused.",
        )

    # 4. Attachments must exist and be files.
    attachment_paths = [Path(p) for p in (attachments or [])]
    if not attachment_paths:
        return _block(
            store,
            app,
            app_id,
            dry_run,
            "missing_attachments",
            "No attachments provided for the application email.",
        )
    missing = [str(p) for p in attachment_paths if not p.is_file()]
    if missing:
        return _block(
            store,
            app,
            app_id,
            dry_run,
            "missing_attachments",
            "Missing attachment file(s): " + ", ".join(missing),
        )

    # 5. Recipient validation & suppression list.
    recipient = str(to_email or "").strip()
    if not recipient or not _EMAIL_RE.match(recipient):
        return _block(
            store,
            app,
            app_id,
            dry_run,
            "invalid_recipient",
            f"Invalid recipient email address: {to_email!r}",
        )
    if _is_suppressed(cfg, store, recipient):
        return _block(
            store,
            app,
            app_id,
            dry_run,
            "suppressed",
            f"Recipient '{recipient}' is on the suppression list.",
        )

    # 6. Job lookup.
    job = store.get_job(job_id) if job_id is not None else None
    if not job:
        return _block(
            store,
            app,
            app_id,
            dry_run,
            "job_not_found",
            f"Job record {job_id} not found.",
        )

    # 6b. Re-check state/legitimacy immediately before any outbound send.
    ineligible = submission_ineligibility_reason(cfg, job)
    if ineligible:
        return _block(
            store,
            app,
            app_id,
            dry_run,
            ineligible,
            f"Job {job_id} is not eligible for submission ({ineligible}).",
        )

    autonomy = cfg.pipeline.get("autonomy", {}) or {}

    # 7. Daily submission cap.
    try:
        daily_cap = int(autonomy.get("daily_submission_cap", 8))
    except Exception:
        daily_cap = 8
    if daily_cap >= 0:
        tz_name = str(cfg.pipeline.get("timezone", "UTC") or "UTC")
        count_today = store.count_submissions_today(tz_name=tz_name)
        if count_today >= daily_cap:
            return _block(
                store,
                app,
                app_id,
                dry_run,
                "daily_cap",
                f"Daily submission cap reached ({count_today}/{daily_cap}).",
            )

    # 8. Company cooldown.
    try:
        cooldown_days = int(autonomy.get("company_cooldown_days", 30))
    except Exception:
        cooldown_days = 30
    if cooldown_days > 0:
        company_norm = str(job.get("company_norm") or "").strip()
        if company_norm:
            prior_company = store.count_company_applications_since(company_norm, days=cooldown_days)
            if prior_company > 0:
                return _block(
                    store,
                    app,
                    app_id,
                    dry_run,
                    "company_cooldown",
                    (
                        f"Company cooldown active: {prior_company} prior submission(s) within "
                        f"{cooldown_days} days for '{job.get('company')}'."
                    ),
                )

    # 9. Build MIME message (validates attachments/readability even in dry-run).
    try:
        from_addr = _resolve_from_address(cfg, profile)
        msg = EmailMessage()
        msg["From"] = from_addr
        msg["To"] = recipient
        msg["Subject"] = str(subject)
        msg["Date"] = formatdate(localtime=False)
        domain = from_addr.split("@", 1)[1] if "@" in from_addr else "jobsearch.local"
        message_id = make_msgid(domain=domain)
        msg["Message-ID"] = message_id
        msg.set_content(str(body))
        for path in attachment_paths:
            ctype, encoding = mimetypes.guess_type(path.name)
            if ctype is None or encoding is not None:
                suffix = path.suffix.lower()
                if suffix == ".pdf":
                    ctype = "application/pdf"
                elif suffix == ".docx":
                    ctype = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
                elif suffix == ".doc":
                    ctype = "application/msword"
                else:
                    ctype = "application/octet-stream"
            maintype, subtype = ctype.split("/", 1)
            msg.add_attachment(
                path.read_bytes(),
                maintype=maintype,
                subtype=subtype,
                filename=path.name,
            )
    except Exception as exc:
        return _block(
            store,
            app,
            app_id,
            dry_run,
            "message_build_failed",
            f"Failed to build MIME message: {exc}",
        )

    message_id = str(msg["Message-ID"])
    common = {
        "to": recipient,
        "subject": str(subject),
        "attachments": [str(p) for p in attachment_paths],
        "message_id": message_id,
    }

    # 10. Dry-run: completely simulated, no SMTP touch, no status mutation.
    if dry_run:
        try:
            store.log_event(
                "submission.email.dry_run",
                job_id=job_id,
                application_id=app_id,
                actor="submit",
                payload={
                    "to": recipient,
                    "subject": str(subject),
                    "attachments": common["attachments"],
                    "message_id": message_id,
                    "idempotency_key": app.get("idempotency_key"),
                },
            )
        except Exception:
            pass
        return _make_result(app_id, True, "dry_run", **common)

    # 11. Resolve SMTP config (before transitioning status).
    email_cfg = cfg.pipeline.get("email_apply", {}) or {}
    host = os.environ.get(str(email_cfg.get("smtp_host_env", "JOBSEARCH_SMTP_HOST")), "").strip()
    port_raw = os.environ.get(str(email_cfg.get("smtp_port_env", "JOBSEARCH_SMTP_PORT")), "587").strip()
    try:
        port = int(port_raw) if port_raw else 587
    except Exception:
        port = 587
    user = os.environ.get(str(email_cfg.get("smtp_user_env", "JOBSEARCH_SMTP_USER")), "").strip()
    password = os.environ.get(str(email_cfg.get("smtp_pass_env", "JOBSEARCH_SMTP_PASS")), "")
    if smtp_factory is None and not host:
        return _block(
            store,
            app,
            app_id,
            dry_run,
            "smtp_not_configured",
            "SMTP host environment variable is not configured.",
        )

    # 12. Atomic approved -> submitting transition guards concurrent double-sends.
    now_iso = utcnow_iso()
    transitioned = False
    with store.write_tx() as conn:
        cur = conn.execute(
            """
            UPDATE applications
            SET status = ?, attempts = attempts + 1, updated_at = ?
            WHERE id = ? AND status = ? AND submitted_at IS NULL
            """,
            ("submitting", now_iso, app_id, status_before),
        )
        transitioned = cur.rowcount == 1
    if not transitioned:
        return _block(
            store,
            app,
            app_id,
            dry_run,
            "already_submitted",
            "At-most-once guard: application state changed before send; send aborted.",
        )

    try:
        store.log_event(
            "submission.email.sending",
            job_id=job_id,
            application_id=app_id,
            actor="submit",
            payload={
                "to": recipient,
                "subject": str(subject),
                "attachments": common["attachments"],
                "message_id": message_id,
                "idempotency_key": app.get("idempotency_key"),
            },
        )
    except Exception:
        pass

    # 13. Send via SMTP (or injected factory). Any error here is ambiguous/terminal.
    smtp = None
    try:
        smtp = _open_smtp(smtp_factory, host, port)
        _call_if_present(smtp, "ehlo")
        if port != 465:
            _call_if_present(smtp, "starttls")
        if user:
            login = getattr(smtp, "login", None)
            if callable(login):
                login(user, password)
        send_message = getattr(smtp, "send_message", None)
        if callable(send_message):
            send_message(msg)
        else:
            sendmail = getattr(smtp, "sendmail", None)
            if not callable(sendmail):
                raise RuntimeError("SMTP client has neither send_message nor sendmail")
            sendmail(from_addr, [recipient], msg.as_string())
    except Exception as exc:
        error_text = f"{type(exc).__name__}: {exc}"
        payload = {
            "adapter": "direct_email",
            "to": recipient,
            "subject": str(subject),
            "message_id": message_id,
            "attachments": common["attachments"],
            "error": error_text,
        }
        try:
            now_iso = utcnow_iso()
            with store.write_tx() as conn:
                conn.execute(
                    """
                    UPDATE applications
                    SET status = ?, needs_user_reason = ?, result_json = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        "outcome_unknown",
                        "Email send outcome unknown — verify with the recipient manually; do not auto-retry.",
                        json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str),
                        now_iso,
                        app_id,
                    ),
                )
                if job_id is not None:
                    conn.execute(
                        "UPDATE jobs SET pipeline_state = ?, failure_class = ?, updated_at = ? WHERE id = ?",
                        ("needs_user", "outcome_unknown", now_iso, job_id),
                    )
            store.log_event(
                "submission.email.outcome_unknown",
                job_id=job_id,
                application_id=app_id,
                actor="submit",
                payload={"error": error_text, "to": recipient, "subject": str(subject), "message_id": message_id},
            )
        except Exception:
            pass
        if smtp is not None:
            try:
                quit_fn = getattr(smtp, "quit", None)
                if callable(quit_fn):
                    quit_fn()
            except Exception:
                pass
        return _make_result(
            app_id,
            False,
            "outcome_unknown",
            reason="post_send_error",
            error=error_text,
            needs_user=True,
            **common,
        )

    # 14. Success: close connection best-effort then persist submitted state.
    if smtp is not None:
        for method_name in ("quit", "close"):
            fn = getattr(smtp, method_name, None)
            if callable(fn):
                try:
                    fn()
                    break
                except Exception:
                    continue

    submitted_at = utcnow_iso()
    result_payload = {
        "adapter": "direct_email",
        "to": recipient,
        "subject": str(subject),
        "message_id": message_id,
        "attachments": common["attachments"],
    }
    with store.write_tx() as conn:
        conn.execute(
            """
            UPDATE applications
            SET status = ?, submitted_at = ?, confirmation_id = ?, needs_user_reason = NULL,
                result_json = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                "submitted",
                submitted_at,
                message_id,
                json.dumps(result_payload, ensure_ascii=False, sort_keys=True, default=str),
                submitted_at,
                app_id,
            ),
        )
    try:
        store.log_event(
            "submission.email.sent",
            job_id=job_id,
            application_id=app_id,
            actor="submit",
            payload={
                "to": recipient,
                "subject": str(subject),
                "message_id": message_id,
                "attachments": common["attachments"],
                "idempotency_key": app.get("idempotency_key"),
            },
        )
    except Exception:
        pass
    return _make_result(
        app_id,
        False,
        "submitted",
        confirmation_id=message_id,
        submitted_at=submitted_at,
        **common,
    )


__all__ = [
    "extract_mailto_address",
    "send_email_application",
    "submission_ineligibility_reason",
]
