"""Tier 0 deterministic policy, integrity scanning, and autonomy gates."""

from jobsearch.policy.autonomy import check_safe_tier_eligibility
from jobsearch.policy.integrity import (
    sanitize_untrusted_field,
    scan_untrusted_text,
    score_scam_signals,
)
from jobsearch.policy.t0 import (
    classify_role_lane,
    compute_freshness_score,
    compute_ghost_risk,
    evaluate_tier0,
)

__all__ = [
    "check_safe_tier_eligibility",
    "classify_role_lane",
    "compute_freshness_score",
    "compute_ghost_risk",
    "evaluate_tier0",
    "sanitize_untrusted_field",
    "scan_untrusted_text",
    "score_scam_signals",
]
