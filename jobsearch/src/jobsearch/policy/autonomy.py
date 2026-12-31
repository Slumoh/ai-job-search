"""Staged autonomy safe-tier gate.

Auto-apply is only ever allowed when EVERY guardrail passes.  Any missing or
failed guardrail returns ``False`` with a human-readable reason list.
"""

from __future__ import annotations

import re
from typing import Any

from jobsearch.config import RuntimeConfig
from jobsearch.db.store import JobStore


def _as_float(value: Any, default: float | None = None) -> float | None:
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value: Any, default: int = 0) -> int:
    try:
        if value is None:
            return default
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _norm_company(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (value or "").lower()).strip()


def _is_integrity_flagged(job: dict[str, Any]) -> bool:
    raw = job.get("integrity_flagged")
    if isinstance(raw, bool):
        if raw:
            return True
    elif isinstance(raw, (int, float)):
        if raw != 0:
            return True
    elif isinstance(raw, str) and raw.strip().lower() in {"1", "true", "yes", "medium", "high", "critical"}:
        return True

    severity = str(job.get("integrity_severity") or "").strip().lower()
    if severity in {"medium", "high", "critical"}:
        return True

    integrity = job.get("integrity")
    if isinstance(integrity, dict):
        if integrity.get("flagged"):
            return True
        sev = str(integrity.get("severity") or "").strip().lower()
        if sev in {"medium", "high", "critical"}:
            return True

    flags = job.get("integrity_flags")
    if isinstance(flags, (list, tuple)) and len(flags) > 0:
        return True
    return False


def check_safe_tier_eligibility(
    job: dict[str, Any],
    cfg: RuntimeConfig,
    store: JobStore,
    *,
    adapter_name: str,
    unknown_questions: list[str],
) -> tuple[bool, list[str]]:
    """Verify every safe-tier auto-apply guardrail.

    Returns ``(eligible, reasons)``.  ``reasons`` is empty when eligible and
    contains one or more failure reasons otherwise.
    """
    reasons: list[str] = []
    pipeline = cfg.pipeline or {}
    autonomy = pipeline.get("autonomy", {}) or {}
    thresholds = (cfg.rubric or {}).get("thresholds", {}) or {}

    # 1. Global kill-switch must be explicitly enabled.
    if not bool(autonomy.get("enable_auto_apply_safe_tier", False)):
        reasons.append("auto_apply_disabled: pipeline.autonomy.enable_auto_apply_safe_tier is false")

    # 2. Pipeline global pause.
    if store.is_paused():
        reasons.append("pipeline_paused: global pause flag is active")

    # 3. Adapter allowlist.
    allowlist = autonomy.get("safe_tier_allowlist", ["direct_email"]) or []
    allowed_names = {str(name).strip().lower() for name in allowlist}
    if str(adapter_name).strip().lower() not in allowed_names:
        reasons.append(f"adapter_not_allowlisted: {adapter_name}")

    # 4. Integrity / prompt-injection guard.
    if _is_integrity_flagged(job):
        reasons.append("integrity_flagged: job text has medium+ integrity findings")

    # 5. Scam / ghost risk thresholds.
    max_scam = _as_float(thresholds.get("max_scam_risk_apply"), 25.0) or 0.0
    max_ghost = _as_float(thresholds.get("max_ghost_risk_apply"), 45.0) or 0.0

    scam_risk = _as_int(job.get("scam_risk"), 0)
    if scam_risk >= max_scam:
        reasons.append(f"scam_risk_too_high: {scam_risk} >= {max_scam:g}")

    ghost_risk = _as_int(job.get("ghost_risk"), 0)
    if ghost_risk >= max_ghost:
        reasons.append(f"ghost_risk_too_high: {ghost_risk} >= {max_ghost:g}")

    # 6. Worth-it and confidence thresholds.
    apply_now = _as_float(thresholds.get("apply_now_worth_it"), 68.0) or 0.0
    min_conf = _as_float(thresholds.get("min_confidence_auto"), 0.78) or 0.0

    worth_it = _as_float(job.get("worth_it_score"))
    if worth_it is None:
        reasons.append("worth_it_missing: worth_it_score is required")
    elif worth_it < apply_now:
        reasons.append(f"worth_it_below_apply_now: {worth_it:g} < {apply_now:g}")

    confidence = _as_float(job.get("confidence"))
    if confidence is None:
        reasons.append("confidence_missing: confidence is required")
    elif confidence < min_conf:
        reasons.append(f"confidence_below_min_auto: {confidence:g} < {min_conf:g}")

    # 7. Unknown screening questions must be zero.
    nonempty_questions = [q for q in (unknown_questions or []) if str(q).strip()]
    if nonempty_questions:
        reasons.append(
            f"unknown_questions_present: {len(nonempty_questions)} unresolved question(s)"
        )

    # 8. Daily submission cap.
    daily_cap = _as_int(autonomy.get("daily_submission_cap"), 8)
    try:
        submitted_today = store.count_submissions_today()
    except Exception:
        submitted_today = 0
        reasons.append("submission_count_unavailable: could not verify daily cap")
    if submitted_today >= daily_cap:
        reasons.append(f"daily_submission_cap_reached: {submitted_today} >= {daily_cap}")

    # 9. Company cooldown.
    cooldown_days = _as_int(autonomy.get("company_cooldown_days"), 30)
    if cooldown_days > 0:
        company_norm = str(job.get("company_norm") or "").strip()
        if not company_norm:
            company_norm = _norm_company(str(job.get("company") or ""))
        try:
            company_count = store.count_company_applications_since(
                company_norm, days=cooldown_days
            )
        except Exception:
            company_count = 0
            reasons.append("company_cooldown_unavailable: could not verify cooldown")
        if company_count > 0:
            reasons.append(
                f"company_cooldown_active: {company_norm or job.get('company', '')} "
                f"had {company_count} submission(s) within {cooldown_days} days"
            )

    return len(reasons) == 0, reasons
