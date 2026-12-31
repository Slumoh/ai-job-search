"""Deterministic server-side scoring rubric and verdict routing.

LLM evaluation agents only submit subscores + evidence (Tier1EvalSubmission /
Tier2EvalSubmission).  Every weighted sum, lane multiplier, risk cap, ghost
penalty, legitimacy tier, verdict, and next pipeline state is computed here in
Python so a prompt-injected model or manipulated submission cannot inflate a
score or bypass a scam block.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from jobsearch.config import RuntimeConfig
from jobsearch.models import (
    ComputedScoreResult,
    LegitimacyTier,
    PipelineState,
    RoleLane,
    Tier1EvalSubmission,
    Tier2EvalSubmission,
)
from jobsearch.policy.t0 import compute_freshness_score


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        if value is None:
            return default
        return int(round(float(value)))
    except (TypeError, ValueError):
        return default


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _parse_t0_flags(job: dict[str, Any]) -> dict[str, Any]:
    raw = job.get("t0_flags_json")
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


def _job_hard_blocked(job: dict[str, Any]) -> bool:
    for key in ("scam_hard_block", "hard_block", "t0_hard_block", "scam_blocked"):
        if job.get(key):
            return True
    if str(job.get("legitimacy_tier") or "").strip().lower() == LegitimacyTier.SCAM_BLOCKED.value:
        return True
    flags = _parse_t0_flags(job)
    for key in ("scam_hard_block", "hard_block", "t0_hard_block", "scam_blocked"):
        if flags.get(key):
            return True
    raw_flags = job.get("t0_flags_json")
    if isinstance(raw_flags, (dict, str)):
        blob = (
            json.dumps(raw_flags, ensure_ascii=False).lower()
            if isinstance(raw_flags, dict)
            else str(raw_flags).lower()
        )
        if "scam_hard_block" in blob and not re.search(r'"scam_hard_block"\s*:\s*false', blob):
            return True
        if re.search(r'"?hard_block"?\s*[:=]\s*true', blob):
            return True
    reject_reasons = job.get("reject_reasons")
    if isinstance(reject_reasons, (list, tuple)):
        if any("scam_hard_block" in str(r).lower() for r in reject_reasons):
            return True
    return False


def _is_integrity_flagged(job: dict[str, Any]) -> bool:
    raw = job.get("integrity_flagged")
    if isinstance(raw, bool):
        if raw:
            return True
    elif isinstance(raw, (int, float)):
        if raw != 0:
            return True
    elif isinstance(raw, str) and raw.strip().lower() in {
        "1",
        "true",
        "yes",
        "medium",
        "high",
        "critical",
    }:
        return True
    severity = _integrity_severity(job)
    if severity in {"medium", "high", "critical"}:
        return True
    flags = job.get("integrity_flags")
    if isinstance(flags, (list, tuple)) and len(flags) > 0:
        return True
    return False


def _integrity_severity(job: dict[str, Any]) -> str:
    sev = str(job.get("integrity_severity") or "").strip().lower()
    if sev:
        return sev
    integrity = job.get("integrity")
    if isinstance(integrity, dict):
        sev = str(integrity.get("severity") or "").strip().lower()
        if sev:
            return sev
        if integrity.get("flagged"):
            return "medium"
    return "none"


def _is_verified(job: dict[str, Any]) -> bool:
    for key in ("verified", "company_verified", "is_verified"):
        val = job.get(key)
        if isinstance(val, bool) and val:
            return True
        if isinstance(val, (int, float)) and val:
            return True
    status = str(job.get("verification_status") or "").strip().lower()
    if status in {"verified", "confirmed"}:
        return True
    tier = str(job.get("legitimacy_tier") or "").strip().lower()
    return tier == LegitimacyTier.VERIFIED.value


def _resolve_lane(sub: Tier1EvalSubmission, job: dict[str, Any]) -> RoleLane:
    raw = job.get("role_lane")
    if raw is not None and str(raw).strip():
        try:
            lane = RoleLane(str(raw).strip().lower())
            if lane != RoleLane.UNCLASSIFIED:
                return lane
        except ValueError:
            pass
    return sub.role_lane


def _resolve_freshness(job: dict[str, Any], cfg: RuntimeConfig | None = None) -> int:
    if job.get("freshness_score") is not None:
        return max(0, min(100, _safe_int(job.get("freshness_score"), 50)))
    posted = job.get("posted_at") or job.get("date_posted")
    first_seen = job.get("first_seen_at")
    role_lane: RoleLane | None = None
    raw_lane = job.get("role_lane")
    if raw_lane is not None and str(raw_lane).strip():
        try:
            role_lane = RoleLane(str(raw_lane).strip().lower())
        except ValueError:
            role_lane = None
    freshness_cfg: dict[str, Any] = {}
    if cfg is not None:
        try:
            freshness_cfg = (
                (cfg.rubric.get("tier0_filters", {}) or {}).get("freshness", {}) or {}
            )
        except Exception:
            freshness_cfg = {}

    def _f(name: str, default: float) -> float:
        try:
            value = freshness_cfg.get(name, default)
            return float(default if value is None else value)
        except (TypeError, ValueError):
            return default

    score, _band = compute_freshness_score(
        posted,
        first_seen,
        title=str(job.get("title") or ""),
        role_lane=role_lane,
        p3_decay_days=_f("p3_decay_days", 42.0),
        p3_floor=_f("p3_floor", 15.0),
        p3_full_stale_days=_f("p3_full_stale_days", 90.0),
        grad_program_grace_days=_f("grad_program_grace_days", 60.0),
        grad_program_floor=_f("grad_program_floor", 35.0),
    )
    return score


def _resolve_legitimacy(
    *,
    job: dict[str, Any],
    scam_risk: int,
    ghost_risk: int,
    scam_hard_block: int,
    max_scam_risk_apply: int,
    max_ghost_risk_apply: int,
) -> LegitimacyTier:
    ranks = {
        LegitimacyTier.VERIFIED: 0,
        LegitimacyTier.LIKELY_LEGIT: 1,
        LegitimacyTier.CAUTION: 2,
        LegitimacyTier.SUSPICIOUS: 3,
        LegitimacyTier.SCAM_BLOCKED: 4,
    }
    if scam_risk >= scam_hard_block or _job_hard_blocked(job):
        computed = LegitimacyTier.SCAM_BLOCKED
    else:
        severity = _integrity_severity(job)
        integrity_flagged = _is_integrity_flagged(job)
        if severity in {"high", "critical"} or scam_risk >= 45 or ghost_risk >= 65:
            computed = LegitimacyTier.SUSPICIOUS
        elif integrity_flagged or scam_risk >= max_scam_risk_apply or ghost_risk >= max_ghost_risk_apply:
            computed = LegitimacyTier.CAUTION
        elif _is_verified(job):
            computed = LegitimacyTier.VERIFIED
        else:
            computed = LegitimacyTier.LIKELY_LEGIT

    stored_raw = str(job.get("legitimacy_tier") or "").strip().lower()
    if stored_raw:
        try:
            stored = LegitimacyTier(stored_raw)
        except ValueError:
            stored = None
        if stored is not None and ranks[stored] > ranks[computed]:
            computed = stored
    return computed


def _exploration_selected(job: dict[str, Any], cfg: RuntimeConfig) -> bool:
    # Explicit scheduler marker always wins.
    for key in (
        "exploration_eligible",
        "exploration_budget",
        "is_exploration",
        "is_exploration_candidate",
        "exploration",
        "under_exploration_budget",
        "exploration_selected",
    ):
        if key in job and job.get(key) is not None:
            val = job.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                return val > 0
            return bool(val)

    budgets = (cfg.pipeline or {}).get("budgets", {}) or {}
    share = _safe_float(budgets.get("exploration_share"), 0.0)
    if share <= 0.0:
        return False
    # A full-share budget config is used by tests / explicit exploration runs.
    if share >= 1.0:
        return True

    # Deterministic exploration bucket: explicitly provided buckets win, else
    # derive a stable 0.0..1.0 value from the job id (or canonical key fallback).
    bucket_value = job.get("exploration_bucket")
    if bucket_value is not None:
        try:
            return float(bucket_value) < share
        except (TypeError, ValueError):
            pass

    job_id = job.get("id")
    if job_id is None:
        job_id = job.get("job_id")
    seed = str(job_id) if job_id is not None else str(job.get("canonical_key") or "")
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()
    bucket = int(digest[:8], 16) / 0x100000000
    return bucket < share


def _compute_score(
    sub: Tier1EvalSubmission | Tier2EvalSubmission,
    job: dict[str, Any],
    cfg: RuntimeConfig,
    *,
    tier: str,
) -> ComputedScoreResult:
    rubric = cfg.rubric or {}
    thresholds = rubric.get("thresholds", {}) or {}

    def threshold(name: str, default: float) -> float:
        return _safe_float(thresholds.get(name), default)

    t1_pass_to_t2 = threshold("t1_pass_to_t2", 52.0)
    apply_now_worth_it = threshold("apply_now_worth_it", 68.0)
    shortlist_worth_it = threshold("shortlist_worth_it", 55.0)
    verify_first_min_freshness = threshold("verify_first_min_freshness", 30.0)
    max_scam_risk_apply = threshold("max_scam_risk_apply", 25.0)
    max_ghost_risk_apply = threshold("max_ghost_risk_apply", 45.0)
    scam_hard_block = threshold("scam_hard_block", 65.0)

    reasons: list[str] = []

    # ----- Server-side fit score ----------------------------------------
    fit_weights = rubric.get("fit_weights", {}) or {}
    w_tech = _safe_float(fit_weights.get("technical"), 0.30)
    w_exp = _safe_float(fit_weights.get("experience"), 0.25)
    w_beh = _safe_float(fit_weights.get("behavioral"), 0.15)
    w_gate = _safe_float(fit_weights.get("career_gateway"), 0.30)
    fit_raw = (
        float(sub.technical_fit) * w_tech
        + float(sub.experience_fit) * w_exp
        + float(sub.behavioral_fit) * w_beh
        + float(sub.career_gateway_value) * w_gate
    )
    fit_score = _clamp(fit_raw, 0.0, 100.0)

    # ----- Combined deterministic + LLM risk scores ----------------------
    det_scam = _safe_int(job.get("scam_risk"), 0)
    llm_scam = int(sub.scam_risk_llm)
    scam_risk = max(0, min(100, max(det_scam, llm_scam)))
    hard_blocked = _job_hard_blocked(job)
    if hard_blocked:
        scam_risk = 100
    if scam_risk >= int(scam_hard_block):
        hard_blocked = True

    det_ghost = _safe_int(job.get("ghost_risk"), 0)
    ghost_risk = max(0, min(100, max(det_ghost, int(sub.ghost_risk_llm))))

    freshness_score = _resolve_freshness(job, cfg)
    lane = _resolve_lane(sub, job)
    lane_multipliers = rubric.get("lane_multipliers", {}) or {}
    lane_multiplier = _safe_float(lane_multipliers.get(lane.value), 1.0)
    if lane_multiplier <= 0.0:
        lane_multiplier = 1.0

    # ----- Worth It composite -------------------------------------------
    worth_weights = rubric.get("worth_it_weights", {}) or {}
    w_fit = _safe_float(worth_weights.get("fit"), 0.35)
    w_cg = _safe_float(worth_weights.get("career_gateway"), 0.25)
    w_rf = _safe_float(worth_weights.get("remote_flex"), 0.15)
    w_pe = _safe_float(worth_weights.get("pay_effort"), 0.15)
    w_fr = _safe_float(worth_weights.get("freshness"), 0.10)

    raw_worth = (
        fit_score * w_fit
        + float(sub.career_gateway_value) * w_cg
        + float(sub.remote_flex_value) * w_rf
        + float(sub.pay_effort_value) * w_pe
        + float(freshness_score) * w_fr
    )
    worth = _clamp(raw_worth * lane_multiplier, 0.0, 100.0)
    reasons.append(f"lane_multiplier: {lane.value} x{lane_multiplier:g}")

    # ----- Scam hard block / cap -----------------------------------------
    if hard_blocked and scam_risk >= int(scam_hard_block):
        worth = 0.0
        reasons.append(
            f"scam_hard_block: combined scam risk {scam_risk} >= {int(scam_hard_block)}"
        )
    elif scam_risk >= max_scam_risk_apply:
        capped = min(worth, shortlist_worth_it)
        if capped < worth:
            worth = capped
        reasons.append(
            f"scam_risk_cap: scam risk {scam_risk} >= {max_scam_risk_apply:g}; "
            f"worth capped at {shortlist_worth_it:g}"
        )

    # ----- Ghost risk penalty --------------------------------------------
    if ghost_risk >= max_ghost_risk_apply:
        penalty = min(30.0, 5.0 + (ghost_risk - max_ghost_risk_apply) * 0.6)
        worth = max(0.0, worth - penalty)
        reasons.append(
            f"ghost_risk_penalty: -{penalty:.2f} (ghost risk {ghost_risk} >= "
            f"{max_ghost_risk_apply:g})"
        )

    # ----- Location / work-rights gate -----------------------------------
    location_fail = not bool(sub.location_pass)
    work_rights_fail = not bool(sub.work_rights_pass)
    if location_fail or work_rights_fail:
        worth = min(worth, 25.0)
        if location_fail:
            reasons.append("location_fail: location_pass=false")
        if work_rights_fail:
            reasons.append("work_rights_fail: work_rights_pass=false")

    worth = round(_clamp(worth, 0.0, 100.0), 2)
    fit_score = round(fit_score, 2)

    legitimacy = _resolve_legitimacy(
        job=job,
        scam_risk=scam_risk,
        ghost_risk=ghost_risk,
        scam_hard_block=int(scam_hard_block),
        max_scam_risk_apply=int(max_scam_risk_apply),
        max_ghost_risk_apply=int(max_ghost_risk_apply),
    )

    # ----- Verdict & next_state routing ----------------------------------
    if hard_blocked and scam_risk >= int(scam_hard_block):
        verdict = "scam_blocked"
        next_state = PipelineState.T0_REJECTED
        reasons.append(f"verdict={verdict}")
    elif location_fail or work_rights_fail:
        verdict = "skip"
        next_state = (
            PipelineState.T1_REJECTED if tier == "tier1" else PipelineState.T2_SKIPPED
        )
        reasons.append(f"verdict={verdict}")
    elif (
        worth >= apply_now_worth_it
        and freshness_score < verify_first_min_freshness
        and not _is_verified(job)
    ):
        verdict = "verify_first"
        next_state = PipelineState.VERIFY_FIRST
        reasons.append(
            f"freshness_verify_first: freshness {freshness_score} < "
            f"{verify_first_min_freshness:g} and company not verified"
        )
        reasons.append(f"verdict={verdict}")
    elif tier == "tier1":
        if worth >= t1_pass_to_t2:
            next_state = PipelineState.T2_PENDING
            verdict = "apply_now" if worth >= apply_now_worth_it else "shortlist"
            reasons.append("tier1_pass_to_t2")
        else:
            verdict = "skip"
            next_state = PipelineState.T1_REJECTED
            reasons.append(
                f"tier1_below_pass_threshold: {worth} < {t1_pass_to_t2:g}"
            )
        reasons.append(f"verdict={verdict}")
    else:
        if worth >= apply_now_worth_it:
            verdict = "apply_now"
            next_state = PipelineState.TAILOR_PENDING
            reasons.append("tier2_apply_now_to_tailor")
        elif worth >= shortlist_worth_it:
            verdict = "shortlist"
            if _exploration_selected(job, cfg):
                next_state = PipelineState.TAILOR_PENDING
                reasons.append("tier2_shortlist_exploration_to_tailor")
            else:
                next_state = PipelineState.T2_SKIPPED
                reasons.append("tier2_shortlist_not_selected_for_exploration")
        else:
            verdict = "skip"
            next_state = PipelineState.T2_SKIPPED
            reasons.append(f"tier2_below_shortlist: {worth} < {shortlist_worth_it:g}")
        reasons.append(f"verdict={verdict}")

    return ComputedScoreResult(
        fit_score=fit_score,
        worth_it_score=worth,
        scam_risk=scam_risk,
        ghost_risk=ghost_risk,
        freshness_score=freshness_score,
        legitimacy_tier=legitimacy,
        verdict=verdict,
        next_state=next_state,
        reasons=reasons,
    )


def compute_tier1_score(
    sub: Tier1EvalSubmission,
    job: dict[str, Any],
    cfg: RuntimeConfig,
) -> ComputedScoreResult:
    """Compute deterministic Tier 1 score and routing."""
    return _compute_score(sub, job, cfg, tier="tier1")


def compute_tier2_score(
    sub: Tier2EvalSubmission,
    job: dict[str, Any],
    cfg: RuntimeConfig,
) -> ComputedScoreResult:
    """Compute deterministic Tier 2 score and routing."""
    return _compute_score(sub, job, cfg, tier="tier2")
