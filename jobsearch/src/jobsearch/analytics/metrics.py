"""Zero-token SQL funnel analytics with an explicit small-sample guard.

All metrics are computed from local SQLite tables only (no network, no LLM calls).
Every funnel total and slice carries ``low_sample`` / raw-counts-only semantics:
percentages are *never* emitted when the cohort size is below 20, because tiny
cohorts produce misleading conversion claims.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any
from zoneinfo import ZoneInfo

from jobsearch.db.store import JobStore, utcnow, utcnow_iso

DEFAULT_MIN_SAMPLE = 20

FUNNEL_STAGES: tuple[str, ...] = (
    "discovered",
    "t0_rejected",
    "t1",
    "t2",
    "tailored",
    "approved",
    "submitted",
    "interview",
    "offer",
)

SLICE_DIMENSIONS: tuple[str, ...] = (
    "primary_source_id",
    "role_lane",
    "priority_band",
    "submission_tier",
    "template_version",
)

# Dimension name in the metrics table -> slice key used in the returned dict.
_METRIC_DIMENSION_MAP = {
    "primary_source_id": "source",
    "role_lane": "role_lane",
    "priority_band": "freshness",
    "submission_tier": "submission_tier",
    "template_version": "template",
}


def _resolve_tz(tz_name: str | None) -> tzinfo:
    if not tz_name:
        return timezone.utc
    try:
        return ZoneInfo(str(tz_name))
    except Exception:
        return timezone.utc


def resolve_period_key(now: datetime | None = None, tz_name: str | None = None) -> str:
    """Return the ISO week key (``YYYY-Www``) in ``tz_name`` (default UTC)."""
    tz = _resolve_tz(tz_name)
    dt = now if now is not None else utcnow()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local_dt = dt.astimezone(tz)
    iso = local_dt.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _period_bounds(
    period_key: str | None, tz_name: str | None = None
) -> tuple[str | None, str | None]:
    """Return inclusive-start / exclusive-end ISO bounds for a period key.

    Supports ``YYYY-Www`` (ISO week), ``YYYY-MM-DD`` (day), ``YYYY-MM`` (month),
    and ``YYYY`` (year). Period boundaries are interpreted in ``tz_name``
    (default UTC) and emitted as UTC ISO timestamps.
    ``None``, ``all``, or opaque keys mean no time filter.
    """
    if not period_key or period_key.lower() == "all":
        return None, None

    tz = _resolve_tz(tz_name)
    key = period_key.strip()
    m = re.fullmatch(r"(\d{4})-W(\d{2})", key)
    if m:
        start = datetime.fromisocalendar(int(m.group(1)), int(m.group(2)), 1).replace(
            tzinfo=tz
        )
        return _iso(start), _iso(start + timedelta(days=7))

    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", key)
    if m:
        start = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=tz)
        return _iso(start), _iso(start + timedelta(days=1))

    m = re.fullmatch(r"(\d{4})-(\d{2})", key)
    if m:
        year, month = int(m.group(1)), int(m.group(2))
        if 1 <= month <= 12:
            start = datetime(year, month, 1, tzinfo=tz)
            end = (
                datetime(year + 1, 1, 1, tzinfo=tz)
                if month == 12
                else datetime(year, month + 1, 1, tzinfo=tz)
            )
            return _iso(start), _iso(end)

    m = re.fullmatch(r"(\d{4})", key)
    if m:
        year = int(m.group(1))
        start = datetime(year, 1, 1, tzinfo=tz)
        end = datetime(year + 1, 1, 1, tzinfo=tz)
        return _iso(start), _iso(end)

    return None, None


def _sql_in_list(values: tuple[str, ...]) -> str:
    return ", ".join("'" + v.replace("'", "''") + "'" for v in values)


_T1_STATES = (
    "t1_scoring",
    "t1_rejected",
    "t2_pending",
    "t2_scoring",
    "t2_skipped",
    "verify_first",
    "tailor_pending",
    "tailoring",
    "render_pending",
    "qa_failed",
    "draft_ready",
    "awaiting_approval",
    "approved",
    "submitting",
    "submitted",
    "outcome_unknown",
    "needs_user",
)

_T2_STATES = (
    "t2_pending",
    "t2_scoring",
    "t2_skipped",
    "verify_first",
    "tailor_pending",
    "tailoring",
    "render_pending",
    "qa_failed",
    "draft_ready",
    "awaiting_approval",
    "approved",
    "submitting",
    "submitted",
    "outcome_unknown",
    "needs_user",
)

_TAILORED_STATES = (
    "render_pending",
    "qa_failed",
    "draft_ready",
    "awaiting_approval",
    "approved",
    "submitting",
    "submitted",
    "outcome_unknown",
    "needs_user",
)

_APPROVED_STATES = ("approved", "submitting", "submitted", "outcome_unknown")
_SUBMITTED_STATES = ("submitted", "outcome_unknown")
_SUBMITTED_APP_STATUSES = (
    "submitted",
    "outcome_unknown",
    "interview",
    "offer",
    "rejected",
    "no_response",
    "withdrawn",
)
_APPROVED_APP_STATUSES = (
    "approved",
    "queued",
    "prefilled",
    "submitting",
    "submitted",
    "outcome_unknown",
    "interview",
    "offer",
    "rejected",
    "no_response",
    "withdrawn",
)

_TEMPLATE_EXPR = (
    "COALESCE("
    "(SELECT a.template_version FROM applications a "
    "WHERE a.job_id = j.id ORDER BY a.created_at DESC, a.id DESC LIMIT 1), "
    "(SELECT d.template_name FROM documents d "
    "WHERE d.job_id = j.id ORDER BY d.created_at DESC, d.id DESC LIMIT 1), "
    "'unassigned')"
)

_DIMENSION_EXPR: dict[str, str] = {
    "primary_source_id": "j.primary_source_id",
    "role_lane": "j.role_lane",
    "priority_band": "j.priority_band",
    "submission_tier": "j.submission_tier",
    "template_version": _TEMPLATE_EXPR,
}


def _stage_conditions() -> dict[str, str]:
    t1_states = _sql_in_list(_T1_STATES)
    t2_states = _sql_in_list(_T2_STATES)
    tailored_states = _sql_in_list(_TAILORED_STATES)
    approved_states = _sql_in_list(_APPROVED_STATES)
    submitted_states = _sql_in_list(_SUBMITTED_STATES)
    submitted_app_statuses = _sql_in_list(_SUBMITTED_APP_STATUSES)
    approved_app_statuses = _sql_in_list(_APPROVED_APP_STATUSES)

    return {
        "t0_rejected": "j.pipeline_state = 't0_rejected'",
        "t1": (
            f"(j.pipeline_state IN ({t1_states}) OR EXISTS ("
            "SELECT 1 FROM evaluations e WHERE e.job_id = j.id AND e.tier IN ('t1', 't2')))"
        ),
        "t2": (
            f"(j.pipeline_state IN ({t2_states}) OR EXISTS ("
            "SELECT 1 FROM evaluations e WHERE e.job_id = j.id AND e.tier = 't2'))"
        ),
        "tailored": (
            f"(j.pipeline_state IN ({tailored_states}) OR EXISTS ("
            "SELECT 1 FROM documents d WHERE d.job_id = j.id AND d.kind IN "
            "('tailor_plan', 'cv_pdf', 'cover_pdf', 'cv_html', 'cover_html', 'cv_docx', 'cover_docx')))"
        ),
        "approved": (
            f"(j.pipeline_state IN ({approved_states}) OR EXISTS ("
            "SELECT 1 FROM applications a WHERE a.job_id = j.id AND "
            f"(a.approved_at IS NOT NULL OR a.status IN ({approved_app_statuses}))))"
        ),
        "submitted": (
            f"(j.pipeline_state IN ({submitted_states}) OR EXISTS ("
            "SELECT 1 FROM applications a WHERE a.job_id = j.id AND "
            f"(a.submitted_at IS NOT NULL OR a.status IN ({submitted_app_statuses}))))"
        ),
        "interview": (
            "(EXISTS (SELECT 1 FROM applications a WHERE a.job_id = j.id AND "
            "(a.status IN ('interview', 'offer') OR a.outcome_status IN ('interview', 'offer'))))"
        ),
        "offer": (
            "(EXISTS (SELECT 1 FROM applications a WHERE a.job_id = j.id AND "
            "(a.status = 'offer' OR a.outcome_status = 'offer')))"
        ),
    }


def _coerce_counts(row: Any) -> dict[str, int]:
    counts: dict[str, int] = {}
    for stage in FUNNEL_STAGES:
        val = row[stage]
        counts[stage] = int(val or 0)
    return counts


def _bucket_payload(counts: dict[str, int], min_sample_size: int) -> dict[str, Any]:
    n = counts["discovered"]
    low_sample = n < min_sample_size
    rates: dict[str, float] | None
    if low_sample or n == 0:
        rates = None
    else:
        rates = {
            stage: round((counts[stage] / n) * 100.0, 1)
            for stage in FUNNEL_STAGES
            if stage != "discovered"
        }
    return {
        "n": n,
        "low_sample": low_sample,
        "raw_counts_only": low_sample,
        "counts": counts,
        "rates_pct": rates,
    }


def _query_funnel(
    store: JobStore,
    where_sql: str,
    params: list[Any],
    *,
    dimension_expr: str | None = None,
) -> tuple[dict[str, int], dict[str, dict[str, int]]]:
    conditions = _stage_conditions()
    bucket_select = f"{dimension_expr} AS bucket," if dimension_expr else ""
    group_by = "GROUP BY bucket" if dimension_expr else ""
    stage_sum = ",\n            ".join(
        f"COALESCE(SUM(CASE WHEN {conditions[stage]} THEN 1 ELSE 0 END), 0) AS {stage}"
        for stage in FUNNEL_STAGES[1:]
    )
    sql = f"""
        SELECT
            {bucket_select}
            COUNT(*) AS discovered,
            {stage_sum}
        FROM jobs j
        WHERE {where_sql}
        {group_by}
    """
    with store.read_conn() as conn:
        rows = conn.execute(sql, params).fetchall()

    overall = {stage: 0 for stage in FUNNEL_STAGES}
    buckets: dict[str, dict[str, int]] = {}
    if dimension_expr is None:
        if rows:
            overall = _coerce_counts(rows[0])
        return overall, buckets

    for row in rows:
        counts = _coerce_counts(row)
        bucket = str(row["bucket"] if row["bucket"] is not None else "unknown")
        buckets[bucket] = counts
    for stage in FUNNEL_STAGES:
        overall[stage] = sum(counts[stage] for counts in buckets.values())
    return overall, buckets


def _source_health(store: JobStore, now: datetime) -> dict[str, Any]:
    cutoff_24h = _iso(now - timedelta(hours=24))
    with store.read_conn() as conn:
        source_rows = conn.execute(
            """
            SELECT source_id, kind, tier, enabled, circuit_state, consecutive_failures,
                   last_success_at, open_until
            FROM job_sources
            ORDER BY source_id
            """
        ).fetchall()
        new_rows = conn.execute(
            """
            SELECT primary_source_id, COUNT(*) AS c
            FROM jobs
            WHERE first_seen_at >= ? AND merged_into_id IS NULL
            GROUP BY primary_source_id
            """,
            (cutoff_24h,),
        ).fetchall()

    new_by_source = {str(r["primary_source_id"]): int(r["c"]) for r in new_rows}
    sources: list[dict[str, Any]] = []
    for row in source_rows:
        source_id = str(row["source_id"])
        consecutive = int(row["consecutive_failures"] or 0)
        circuit_state = str(row["circuit_state"] or "closed")
        enabled = bool(row["enabled"])
        sources.append(
            {
                "source_id": source_id,
                "kind": row["kind"],
                "tier": row["tier"],
                "enabled": enabled,
                "last_success_at": row["last_success_at"],
                "circuit_state": circuit_state,
                "consecutive_failures": consecutive,
                "open_until": row["open_until"],
                "new_jobs_24h": new_by_source.get(source_id, 0),
                "healthy": circuit_state == "closed" and consecutive < 5,
            }
        )

    open_sources = [s for s in sources if s["circuit_state"] == "open"]
    degraded = [
        s for s in sources if s["enabled"] and (not s["healthy"] or s["consecutive_failures"] > 0)
    ]
    summary = {
        "total_sources": len(sources),
        "enabled_sources": sum(1 for s in sources if s["enabled"]),
        "healthy_sources": sum(1 for s in sources if s["healthy"]),
        "degraded_sources": len(degraded),
        "open_circuits": len(open_sources),
        "new_jobs_24h": sum(new_by_source.values()),
    }
    return {"summary": summary, "sources": sources}


def _persist_snapshot(
    store: JobStore,
    *,
    period_key: str,
    computed_at: str,
    funnel_payload: dict[str, Any],
    slices_payload: dict[str, dict[str, dict[str, Any]]],
    source_health: dict[str, Any],
) -> None:
    rows: list[tuple[str, str, dict[str, Any]]] = [
        ("funnel", "overall", funnel_payload),
        ("source_health", "summary", source_health),
    ]
    for slice_key, buckets in slices_payload.items():
        dimension = _METRIC_DIMENSION_MAP[slice_key]
        for bucket, payload in buckets.items():
            rows.append((dimension, bucket, payload))

    with store.write_tx() as conn:
        conn.execute("DELETE FROM metrics WHERE period_key = ?", (period_key,))
        for dimension, bucket, payload in rows:
            conn.execute(
                """
                INSERT INTO metrics(period_key, dimension, bucket, metrics_json, computed_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(period_key, dimension, bucket) DO UPDATE SET
                    metrics_json = excluded.metrics_json,
                    computed_at = excluded.computed_at
                """,
                (
                    period_key,
                    dimension,
                    bucket,
                    json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str),
                    computed_at,
                ),
            )


def compute_funnel_metrics(
    store: JobStore,
    *,
    period_key: str | None = None,
    min_sample_size: int = DEFAULT_MIN_SAMPLE,
    tz_name: str | None = None,
) -> dict[str, Any]:
    """Compute the zero-token funnel, slices, and source health via SQL.

    Args:
        store: Open ``JobStore`` pointing at the pipeline SQLite database.
        period_key: ``YYYY-Www`` (default: current ISO week in ``tz_name``),
            ``YYYY-MM-DD``, ``YYYY-MM``, ``YYYY``, or ``all`` / opaque label
            for no time filter.
        min_sample_size: Cohorts below this size are flagged ``low_sample`` and
            have percentages suppressed in favour of raw counts.
        tz_name: IANA timezone used for current-week resolution and period
            boundaries (default UTC).

    Returns:
        Nested dict containing funnel totals, per-dimension slices, source
        health, explicit data limitations, and snapshot metadata.
    """
    min_sample = max(1, int(min_sample_size))
    resolved_period = period_key or resolve_period_key(tz_name=tz_name)
    start_iso, end_iso = _period_bounds(resolved_period, tz_name=tz_name)
    now = utcnow()
    computed_at = utcnow_iso()

    where_clauses = ["j.merged_into_id IS NULL"]
    params: list[Any] = []
    if start_iso is not None and end_iso is not None:
        where_clauses.append("j.first_seen_at >= ? AND j.first_seen_at < ?")
        params.extend([start_iso, end_iso])
    where_sql = " AND ".join(where_clauses)

    overall_counts, _ = _query_funnel(store, where_sql, params)
    funnel_payload = _bucket_payload(overall_counts, min_sample)

    slices_payload: dict[str, dict[str, dict[str, Any]]] = {}
    for slice_key in SLICE_DIMENSIONS:
        _, bucket_counts = _query_funnel(
            store,
            where_sql,
            params,
            dimension_expr=_DIMENSION_EXPR[slice_key],
        )
        slices_payload[slice_key] = {
            bucket: _bucket_payload(counts, min_sample)
            for bucket, counts in sorted(bucket_counts.items())
        }

    source_health = _source_health(store, now)

    # Total jobs across the entire database (useful even when a period is empty).
    with store.read_conn() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS c FROM jobs WHERE merged_into_id IS NULL"
        ).fetchone()
        total_jobs_all_time = int(row["c"]) if row else 0

    low_sample = funnel_payload["low_sample"]
    data_limitations = [
        (
            f"Small-sample guard: cohorts with n < {min_sample} are marked low_sample and "
            "percentages are suppressed in favour of raw counts only."
        ),
        (
            "Outcome states (interview/offer) depend on manual or emailed reporting and are "
            "not exhaustive; absence of an outcome is not evidence of rejection."
        ),
        (
            "Counts are cohort-based on first_seen_at; jobs reposted or re-opened after initial "
            "discovery are not counted again."
        ),
        (
            "Source health reflects local ingestion runs only; external ATS uptime and rate "
            "limits are not measured."
        ),
        (
            "These are structural pipeline counts from local SQLite; they do not measure "
            "writing quality, interviewer sentiment, or model spend."
        ),
    ]

    result: dict[str, Any] = {
        "schema_version": 1,
        "period_key": resolved_period,
        "period_bounds": (
            {"start": start_iso, "end": end_iso} if start_iso and end_iso else None
        ),
        "computed_at": computed_at,
        "min_sample_size": min_sample,
        "low_sample": low_sample,
        "raw_counts_only": low_sample,
        "n": funnel_payload["n"],
        "funnel": funnel_payload,
        "slices": slices_payload,
        "source_health": source_health,
        "total_jobs_all_time": total_jobs_all_time,
        "data_limitations": data_limitations,
    }

    _persist_snapshot(
        store,
        period_key=resolved_period,
        computed_at=computed_at,
        funnel_payload=funnel_payload,
        slices_payload=slices_payload,
        source_health=source_health,
    )
    return result
