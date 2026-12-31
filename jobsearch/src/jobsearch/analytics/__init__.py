"""Closed-loop weekly analytics, zero-token funnel metrics, and tuning reports."""

from jobsearch.analytics.metrics import (
    DEFAULT_MIN_SAMPLE,
    FUNNEL_STAGES,
    compute_funnel_metrics,
    resolve_period_key,
)
from jobsearch.analytics.weekly import build_tuning_proposals, generate_weekly_report

__all__ = [
    "DEFAULT_MIN_SAMPLE",
    "FUNNEL_STAGES",
    "build_tuning_proposals",
    "compute_funnel_metrics",
    "generate_weekly_report",
    "resolve_period_key",
]
