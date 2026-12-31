"""Weekly report generation and guardrailed deterministic tuning proposals."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from jobsearch.analytics.metrics import FUNNEL_STAGES, compute_funnel_metrics, resolve_period_key
from jobsearch.config import RuntimeConfig
from jobsearch.db.store import JobStore
from jobsearch.models import TuneProposal


def _pct(numerator: int, denominator: int) -> str:
    if denominator <= 0:
        return "n/a"
    return f"{(numerator / denominator) * 100.0:.1f}%"


def build_tuning_proposals(
    metrics: dict[str, Any],
    cfg: RuntimeConfig,
) -> list[dict[str, Any]]:
    """Build deterministic, evidence-backed tuning proposals (never auto-applied).

    Performance proposals only fire when the relevant slice has
    ``n >= tuning.min_sample_size`` (default 20). Operational circuit-breaker
    proposals can fire from source health independently.
    """
    min_sample = int((cfg.pipeline.get("tuning") or {}).get("min_sample_size", 20))
    proposals: list[TuneProposal] = []

    # 1) Operational source-health proposals.
    source_slices = metrics.get("slices", {}).get("primary_source_id", {})
    for source in metrics.get("source_health", {}).get("sources", []):
        if source.get("circuit_state") == "open" or int(source.get("consecutive_failures") or 0) >= 5:
            source_id = str(source["source_id"])
            slice_n = int(source_slices.get(source_id, {}).get("n", 0))
            proposals.append(
                TuneProposal(
                    target_config="sources",
                    key_path=f"sources.{source_id}.enabled",
                    current_value=bool(source.get("enabled", True)),
                    proposed_value=False,
                    rationale=(
                        "Source circuit is open after repeated ingestion failures. "
                        "Disable or repair it before the next scan window."
                    ),
                    evidence_summary=(
                        f"{source_id}: circuit_state={source.get('circuit_state')}, "
                        f"consecutive_failures={source.get('consecutive_failures')}, "
                        f"last_success_at={source.get('last_success_at')}"
                    ),
                    sample_size=slice_n,
                )
            )

    # 2) Lane-multiplier proposals, strictly gated by min_sample_size.
    lane_slices = metrics.get("slices", {}).get("role_lane", {})
    lane_mults = (cfg.rubric.get("lane_multipliers") or {}) if isinstance(cfg.rubric, dict) else {}
    for lane, payload in sorted(lane_slices.items()):
        n = int(payload.get("n", 0))
        if n < min_sample:
            continue
        counts = payload.get("counts", {})
        t1_rate = int(counts.get("t1", 0)) / n
        submitted_rate = int(counts.get("submitted", 0)) / n
        current = lane_mults.get(lane)
        if not isinstance(current, (int, float)):
            continue
        if t1_rate < 0.10:
            proposed = round(max(0.50, float(current) - 0.05), 2)
            if proposed != current:
                proposals.append(
                    TuneProposal(
                        target_config="rubric",
                        key_path=f"lane_multipliers.{lane}",
                        current_value=current,
                        proposed_value=proposed,
                        rationale=(
                            "Lane has a very low Tier-1 pass rate across a sufficiently large "
                            "sample; slightly reduce its ranking multiplier."
                        ),
                        evidence_summary=(
                            f"lane={lane}, n={n}, t1={counts.get('t1', 0)} "
                            f"({_pct(int(counts.get('t1', 0)), n)}), "
                            f"submitted={counts.get('submitted', 0)} "
                            f"({_pct(int(counts.get('submitted', 0)), n)})"
                        ),
                        sample_size=n,
                    )
                )
        elif t1_rate > 0.55 and submitted_rate >= 0.05:
            proposed = round(min(1.20, float(current) + 0.03), 2)
            if proposed != current:
                proposals.append(
                    TuneProposal(
                        target_config="rubric",
                        key_path=f"lane_multipliers.{lane}",
                        current_value=current,
                        proposed_value=proposed,
                        rationale=(
                            "Lane shows strong Tier-1 pass-through and real submission activity; "
                            "a small multiplier increase may improve ranking."
                        ),
                        evidence_summary=(
                            f"lane={lane}, n={n}, t1={counts.get('t1', 0)} "
                            f"({_pct(int(counts.get('t1', 0)), n)}), "
                            f"submitted={counts.get('submitted', 0)} "
                            f"({_pct(int(counts.get('submitted', 0)), n)})"
                        ),
                        sample_size=n,
                    )
                )

    return [p.model_dump(mode="json") for p in proposals]


def _render_markdown(
    *,
    period_key: str,
    generated_at: str,
    timezone_name: str,
    metrics: dict[str, Any],
    proposals: list[dict[str, Any]],
) -> str:
    funnel = metrics["funnel"]
    counts = funnel["counts"]
    n = funnel["n"]
    min_sample = metrics["min_sample_size"]
    low_sample = funnel["low_sample"]

    lines: list[str] = []
    lines.append(f"# Weekly Job Search Report — {period_key}")
    lines.append("")
    lines.append(f"- Generated: `{generated_at}`")
    lines.append(f"- Timezone: `{timezone_name}`")
    lines.append(f"- Period: `{period_key}`")
    lines.append(f"- Cohort size (discovered): **{n}**")
    lines.append(f"- Minimum sample threshold: **{min_sample}**")
    lines.append(
        "- Small-sample guard: **ACTIVE — percentages suppressed (raw counts only)**"
        if low_sample
        else "- Small-sample guard: inactive (cohort meets minimum sample threshold)"
    )
    lines.append(f"- Total jobs in database (all time): {metrics.get('total_jobs_all_time', 0)}")
    lines.append("")

    lines.append("## Funnel")
    lines.append("")
    if low_sample:
        lines.append(
            f"> Low sample (n = {n} < {min_sample}): showing raw counts only. "
            "Do not infer conversion rates from this week."
        )
        lines.append("")
    lines.append("| Stage | Count | % of discovered |")
    lines.append("|---|---:|---:|")
    for stage in FUNNEL_STAGES:
        if low_sample:
            rate = "suppressed (low n)"
        elif stage == "discovered":
            rate = "100.0%" if n else "n/a"
        else:
            rate = _pct(counts.get(stage, 0), n)
        lines.append(f"| {stage} | {counts.get(stage, 0)} | {rate} |")
    lines.append("")

    lines.append("## Slices")
    lines.append("")
    for slice_name, buckets in metrics.get("slices", {}).items():
        lines.append(f"### By `{slice_name}`")
        lines.append("")
        if not buckets:
            lines.append("_No data in period._")
            lines.append("")
            continue
        lines.append(
            "| Bucket | n | t1 | t2 | tailored | approved | submitted | interview | offer | Notes |"
        )
        lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---|")
        for bucket, payload in sorted(buckets.items()):
            c = payload["counts"]
            if payload["low_sample"]:
                note = f"low sample (n<{min_sample}); raw counts"
            else:
                note = (
                    f"t1 {_pct(c['t1'], payload['n'])}, "
                    f"submitted {_pct(c['submitted'], payload['n'])}"
                )
            lines.append(
                f"| {bucket} | {payload['n']} | {c['t1']} | {c['t2']} | {c['tailored']} | "
                f"{c['approved']} | {c['submitted']} | {c['interview']} | {c['offer']} | {note} |"
            )
        lines.append("")

    lines.append("## Source Health")
    lines.append("")
    health = metrics.get("source_health", {})
    summary = health.get("summary", {})
    lines.append(
        f"- Total sources: {summary.get('total_sources', 0)} "
        f"(enabled: {summary.get('enabled_sources', 0)}, "
        f"healthy: {summary.get('healthy_sources', 0)}, "
        f"degraded: {summary.get('degraded_sources', 0)}, "
        f"open circuits: {summary.get('open_circuits', 0)})"
    )
    lines.append(f"- New jobs in last 24h: {summary.get('new_jobs_24h', 0)}")
    lines.append("")
    sources = health.get("sources", [])
    if sources:
        lines.append("| Source | Tier | Enabled | Circuit | Failures | Last success | 24h new |")
        lines.append("|---|---|---|---|---:|---|---:|")
        for s in sources:
            lines.append(
                f"| {s['source_id']} | {s.get('tier', '')} | "
                f"{'yes' if s.get('enabled') else 'no'} | {s.get('circuit_state', '')} | "
                f"{s.get('consecutive_failures', 0)} | {s.get('last_success_at') or 'never'} | "
                f"{s.get('new_jobs_24h', 0)} |"
            )
        lines.append("")
    else:
        lines.append("_No sources registered yet._")
        lines.append("")

    lines.append("## Tuning Proposals (Proposed Only — Not Auto-Applied)")
    lines.append("")
    if not proposals:
        lines.append(
            "_No tuning proposals met the evidence/sample-size guardrail this week._"
        )
        lines.append("")
    else:
        for i, p in enumerate(proposals, 1):
            lines.append(f"{i}. **{p['target_config']}** `{p['key_path']}`: "
                         f"`{p['current_value']}` → `{p['proposed_value']}`")
            lines.append(f"   - Rationale: {p['rationale']}")
            lines.append(f"   - Evidence: {p['evidence_summary']}")
            lines.append(f"   - Sample size: {p['sample_size']} (min guard: {min_sample})")
        lines.append("")

    lines.append("## Data Limitations")
    lines.append("")
    if low_sample:
        lines.append(
            f"- **Cohort n = {n} is below the minimum sample size of {min_sample}.** "
            "All percentage claims are suppressed; read raw counts only."
        )
    for limitation in metrics.get("data_limitations", []):
        lines.append(f"- {limitation}")
    lines.append("")
    return "\n".join(lines)


def generate_weekly_report(
    cfg: RuntimeConfig,
    store: JobStore,
) -> tuple[Path, Path, dict[str, Any]]:
    """Compute weekly metrics, write markdown + JSON reports, and return paths/summary."""
    timezone_name = str(cfg.pipeline.get("timezone", "UTC") or "UTC")
    now = datetime.now(timezone.utc)
    generated_at = now.replace(microsecond=0).isoformat()
    period_key = resolve_period_key(now, tz_name=timezone_name)
    min_sample = int((cfg.pipeline.get("tuning") or {}).get("min_sample_size", 20))

    metrics = compute_funnel_metrics(
        store,
        period_key=period_key,
        min_sample_size=min_sample,
        tz_name=timezone_name,
    )
    proposals = build_tuning_proposals(metrics, cfg)

    weekly_dir = cfg.reports_dir / "weekly"
    weekly_dir.mkdir(parents=True, exist_ok=True)
    md_path = weekly_dir / f"{period_key}.md"
    json_path = weekly_dir / f"{period_key}.json"

    markdown = _render_markdown(
        period_key=period_key,
        generated_at=generated_at,
        timezone_name=timezone_name,
        metrics=metrics,
        proposals=proposals,
    )
    md_path.write_text(markdown, encoding="utf-8")

    report_json: dict[str, Any] = {
        "report": {
            "period_key": period_key,
            "generated_at": generated_at,
            "timezone": timezone_name,
            "min_sample_size": min_sample,
            "low_sample": metrics["low_sample"],
            "data_limitations": metrics["data_limitations"],
            "data_limitations_section": {
                "heading": "Data Limitations",
                "items": metrics["data_limitations"],
            },
            "tuning_proposals": proposals,
        },
        "metrics": metrics,
        # Explicit top-level copies for consumers that don't dig into `metrics`.
        "period_key": period_key,
        "generated_at": generated_at,
        "low_sample": metrics["low_sample"],
        "data_limitations": metrics["data_limitations"],
        "data_limitations_section": {
            "heading": "Data Limitations",
            "items": metrics["data_limitations"],
        },
        "tuning_proposals": proposals,
    }
    json_path.write_text(
        json.dumps(report_json, indent=2, sort_keys=True, default=str) + "\n",
        encoding="utf-8",
    )

    summary: dict[str, Any] = {
        "period_key": period_key,
        "generated_at": generated_at,
        "md_path": str(md_path),
        "json_path": str(json_path),
        "low_sample": metrics["low_sample"],
        "min_sample_size": min_sample,
        "n": metrics["n"],
        "funnel_counts": metrics["funnel"]["counts"],
        "source_health_summary": metrics["source_health"]["summary"],
        "tuning_proposals_count": len(proposals),
        "data_limitations": metrics["data_limitations"],
    }
    return md_path, json_path, summary
