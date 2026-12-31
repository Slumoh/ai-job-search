"""Transactional SQLite WAL store with leases, idempotency, dedup, and audit events."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo

SCHEMA_PATH = Path(__file__).with_name("schema.sql")
SCHEMA_VERSION = 1


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def utcnow_iso() -> str:
    return utcnow().replace(microsecond=0).isoformat()


def _json_dumps(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, default=str)


class JobStore:
    """Thread- and multi-process-safe SQLite WAL state machine."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._tls = threading.local()
        self._init_schema()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=15.0,
            isolation_level=None,  # explicit BEGIN IMMEDIATE / COMMIT
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 10000;")
        return conn

    @contextmanager
    def batch_connection(self) -> Iterator[sqlite3.Connection]:
        """Keep one SQLite connection open across a burst (e.g. 500-job scan) to prevent WAL/SHM unlink churn."""
        existing = getattr(self._tls, "conn", None)
        if existing is not None:
            yield existing
            return
        conn = self.connect()
        self._tls.conn = conn
        try:
            yield conn
        finally:
            self._tls.conn = None
            try:
                conn.close()
            except sqlite3.Error:
                pass

    @contextmanager
    def write_tx(self) -> Iterator[sqlite3.Connection]:
        pooled = getattr(self._tls, "conn", None)
        conn = pooled if pooled is not None else self.connect()
        try:
            last_err: sqlite3.OperationalError | None = None
            for attempt in range(4):
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    last_err = None
                    break
                except sqlite3.OperationalError as exc:
                    msg = str(exc).lower()
                    if any(k in msg for k in ("locked", "busy", "disk i/o")):
                        last_err = exc
                        time.sleep(0.05 * (attempt + 1))
                        continue
                    raise
            if last_err is not None:
                raise last_err
            try:
                yield conn
                conn.execute("COMMIT")
            except Exception:
                try:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        finally:
            if pooled is None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass

    @contextmanager
    def read_conn(self) -> Iterator[sqlite3.Connection]:
        pooled = getattr(self._tls, "conn", None)
        if pooled is not None:
            yield pooled
            return
        conn = self.connect()
        try:
            yield conn
        finally:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def _init_schema(self) -> None:
        sql = SCHEMA_PATH.read_text(encoding="utf-8")
        conn = self.connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA wal_autocheckpoint = 1000;")
            conn.executescript(sql)
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT MAX(version) AS v FROM schema_migrations"
            ).fetchone()
            current = row["v"] if row and row["v"] is not None else 0
            if current < SCHEMA_VERSION:
                conn.execute(
                    "INSERT OR IGNORE INTO schema_migrations(version, name, applied_at) VALUES (?, ?, ?)",
                    (SCHEMA_VERSION, "initial_schema", utcnow_iso()),
                )
            conn.execute("COMMIT")
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Key-value state & global kill switch
    # ------------------------------------------------------------------
    def get_kv(self, key: str, default: Any = None) -> Any:
        with self.read_conn() as conn:
            row = conn.execute(
                "SELECT value_json FROM kv_state WHERE key = ?", (key,)
            ).fetchone()
            if not row:
                return default
            return json.loads(row["value_json"])

    def set_kv(self, key: str, value: Any) -> None:
        now = utcnow_iso()
        with self.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO kv_state(key, value_json, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                """,
                (key, _json_dumps(value), now),
            )

    def is_paused(self) -> bool:
        val = self.get_kv("paused", False)
        return bool(val)

    def set_paused(self, paused: bool, actor: str = "user", reason: str = "") -> None:
        self.set_kv("paused", bool(paused))
        self.log_event(
            "pipeline.paused" if paused else "pipeline.resumed",
            actor=actor,
            payload={"reason": reason},
        )

    # ------------------------------------------------------------------
    # Audit events
    # ------------------------------------------------------------------
    def log_event(
        self,
        event_type: str,
        *,
        job_id: int | None = None,
        application_id: int | None = None,
        actor: str = "system",
        payload: dict[str, Any] | None = None,
    ) -> int:
        with self.write_tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO events(event_type, job_id, application_id, actor, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (event_type, job_id, application_id, actor, _json_dumps(payload or {}), utcnow_iso()),
            )
            return int(cur.lastrowid)

    # ------------------------------------------------------------------
    # Source registry & run metrics
    # ------------------------------------------------------------------
    def upsert_source(
        self,
        source_id: str,
        kind: str,
        tier: str = "fast",
        enabled: bool = True,
        config: dict[str, Any] | None = None,
        rate_limit: dict[str, Any] | None = None,
    ) -> None:
        now = utcnow_iso()
        with self.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO job_sources(
                    source_id, kind, tier, enabled, config_json, rate_limit_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_id) DO UPDATE SET
                    kind = excluded.kind,
                    tier = excluded.tier,
                    enabled = excluded.enabled,
                    config_json = excluded.config_json,
                    rate_limit_json = excluded.rate_limit_json,
                    updated_at = excluded.updated_at
                """,
                (
                    source_id,
                    kind,
                    tier,
                    1 if enabled else 0,
                    _json_dumps(config or {}),
                    _json_dumps(rate_limit or {}),
                    now,
                    now,
                ),
            )

    def get_source(self, source_id: str) -> dict[str, Any] | None:
        with self.read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM job_sources WHERE source_id = ?", (source_id,)
            ).fetchone()
            return dict(row) if row else None

    def update_source_health(
        self,
        source_id: str,
        *,
        ok: bool,
        cursor: dict[str, Any] | None = None,
        etag: str | None = None,
        last_modified: str | None = None,
        circuit_failure_threshold: int = 5,
        cooldown_minutes: int = 60,
    ) -> None:
        now = utcnow()
        now_iso = now.replace(microsecond=0).isoformat()
        with self.write_tx() as conn:
            row = conn.execute(
                "SELECT consecutive_failures, cursor_json FROM job_sources WHERE source_id = ?",
                (source_id,),
            ).fetchone()
            if not row:
                return
            if ok:
                new_cursor = _json_dumps(cursor) if cursor is not None else row["cursor_json"]
                conn.execute(
                    """
                    UPDATE job_sources
                    SET circuit_state = 'closed',
                        consecutive_failures = 0,
                        open_until = NULL,
                        last_success_at = ?,
                        cursor_json = ?,
                        etag = COALESCE(?, etag),
                        last_modified = COALESCE(?, last_modified),
                        updated_at = ?
                    WHERE source_id = ?
                    """,
                    (now_iso, new_cursor, etag, last_modified, now_iso, source_id),
                )
            else:
                fails = int(row["consecutive_failures"]) + 1
                circuit = "open" if fails >= circuit_failure_threshold else "closed"
                open_until = (
                    (now + timedelta(minutes=cooldown_minutes)).replace(microsecond=0).isoformat()
                    if circuit == "open"
                    else None
                )
                conn.execute(
                    """
                    UPDATE job_sources
                    SET consecutive_failures = ?,
                        circuit_state = ?,
                        open_until = ?,
                        updated_at = ?
                    WHERE source_id = ?
                    """,
                    (fails, circuit, open_until, now_iso, source_id),
                )

    def record_source_run(
        self,
        source_id: str,
        *,
        started_at: str,
        ok: bool,
        fetched_count: int = 0,
        new_count: int = 0,
        repost_count: int = 0,
        rejected_t0_count: int = 0,
        http_429_count: int = 0,
        latency_ms: int | None = None,
        error_text: str | None = None,
    ) -> int:
        with self.write_tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO source_runs(
                    source_id, started_at, finished_at, ok, fetched_count, new_count,
                    repost_count, rejected_t0_count, http_429_count, latency_ms, error_text
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    source_id,
                    started_at,
                    utcnow_iso(),
                    1 if ok else 0,
                    fetched_count,
                    new_count,
                    repost_count,
                    rejected_t0_count,
                    http_429_count,
                    latency_ms,
                    error_text,
                ),
            )
            return int(cur.lastrowid)

    # ------------------------------------------------------------------
    # Jobs & Sightings upsert + repost tracking
    # ------------------------------------------------------------------
    def upsert_job_and_sighting(
        self,
        *,
        canonical_key: str,
        canonical_url: str,
        apply_url: str | None,
        company: str,
        company_norm: str,
        title: str,
        title_norm: str,
        location: str,
        remote_mode: str,
        employment_type: str | None,
        seniority: str | None,
        salary_min: float | None,
        salary_max: float | None,
        salary_currency: str | None,
        salary_period: str | None,
        posted_at: str | None,
        deadline_at: str | None,
        description_md: str,
        description_hash: str,
        language: str,
        ats_vendor: str | None,
        ats_slug: str | None,
        ats_job_id: str | None,
        is_direct_employer: bool,
        applicant_count: int | None,
        source_id: str,
        external_key: str,
        source_job_id: str | None,
        raw_url: str,
        dedupe_confidence: float = 1.0,
        repost_window_days: int = 90,
    ) -> tuple[int, bool, bool]:
        """Upsert job & sighting atomically.

        Returns (job_id, is_new_job, is_repost).
        NEVER resets first_seen_at on reposts!
        """
        now_iso = utcnow_iso()
        cutoff_iso = (utcnow() - timedelta(days=repost_window_days)).replace(microsecond=0).isoformat()

        with self.write_tx() as conn:
            # 1. Exact canonical_key match
            existing = conn.execute(
                "SELECT id, description_hash, first_seen_at, repost_count FROM jobs WHERE canonical_key = ?",
                (canonical_key,),
            ).fetchone()

            is_new = False
            is_repost = False

            if existing:
                job_id = int(existing["id"])
                # Check if same job seen on a different URL or refreshed content after gap
                prior_sighting = conn.execute(
                    "SELECT id FROM sightings WHERE source_id = ? AND external_key = ?",
                    (source_id, external_key),
                ).fetchone()
                if not prior_sighting:
                    # Cross-portal sighting of the same canonical job
                    pass
                conn.execute(
                    """
                    UPDATE jobs
                    SET last_seen_at = ?,
                        apply_url = COALESCE(?, apply_url),
                        salary_min = COALESCE(?, salary_min),
                        salary_max = COALESCE(?, salary_max),
                        salary_currency = COALESCE(?, salary_currency),
                        salary_period = COALESCE(?, salary_period),
                        deadline_at = COALESCE(?, deadline_at),
                        applicant_count = COALESCE(?, applicant_count),
                        description_md = CASE WHEN length(?) > length(description_md) THEN ? ELSE description_md END,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        now_iso,
                        apply_url,
                        salary_min,
                        salary_max,
                        salary_currency,
                        salary_period,
                        deadline_at,
                        applicant_count,
                        description_md,
                        description_md,
                        now_iso,
                        job_id,
                    ),
                )
            else:
                # Check if this is a true repost: same company_norm + title_norm + normalized location
                # within the repost window under a different URL/key. Multi-city openings at the
                # same company (e.g. Sydney vs London) stay distinct jobs instead of false reposts!
                loc_norm = " ".join((location or "").lower().split())
                repost_parent = conn.execute(
                    """
                    SELECT id, repost_count FROM jobs
                    WHERE company_norm = ?
                      AND title_norm = ?
                      AND LOWER(TRIM(location)) = ?
                      AND first_seen_at >= ?
                    ORDER BY first_seen_at ASC LIMIT 1
                    """,
                    (company_norm, title_norm, loc_norm, cutoff_iso),
                ).fetchone()

                if repost_parent:
                    job_id = int(repost_parent["id"])
                    is_repost = True
                    conn.execute(
                        """
                        UPDATE jobs
                        SET last_seen_at = ?,
                            repost_count = repost_count + 1,
                            apply_url = COALESCE(?, apply_url),
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (now_iso, apply_url, now_iso, job_id),
                    )
                else:
                    is_new = True
                    cur = conn.execute(
                        """
                        INSERT INTO jobs(
                            canonical_key, canonical_url, apply_url, company, company_norm,
                            title, title_norm, location, remote_mode, employment_type,
                            seniority, salary_min, salary_max, salary_currency, salary_period,
                            posted_at, deadline_at, description_md, description_hash, language,
                            ats_vendor, ats_slug, ats_job_id, is_direct_employer, applicant_count,
                            primary_source_id, first_seen_at, last_seen_at, created_at, updated_at
                        ) VALUES (
                            ?, ?, ?, ?, ?,
                            ?, ?, ?, ?, ?,
                            ?, ?, ?, ?, ?,
                            ?, ?, ?, ?, ?,
                            ?, ?, ?, ?, ?,
                            ?, ?, ?, ?, ?
                        )
                        """,
                        (
                            canonical_key,
                            canonical_url,
                            apply_url,
                            company,
                            company_norm,
                            title,
                            title_norm,
                            location,
                            remote_mode,
                            employment_type,
                            seniority,
                            salary_min,
                            salary_max,
                            salary_currency,
                            salary_period,
                            posted_at,
                            deadline_at,
                            description_md,
                            description_hash,
                            language,
                            ats_vendor,
                            ats_slug,
                            ats_job_id,
                            1 if is_direct_employer else 0,
                            applicant_count,
                            source_id,
                            now_iso,
                            now_iso,
                            now_iso,
                            now_iso,
                        ),
                    )
                    job_id = int(cur.lastrowid)

            # Upsert sighting
            conn.execute(
                """
                INSERT INTO sightings(
                    job_id, source_id, external_key, source_job_id, url, apply_url,
                    first_seen_at, last_seen_at, seen_count, status, is_repost,
                    date_posted_seen, content_hash, dedupe_confidence
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, 'active', ?, ?, ?, ?)
                ON CONFLICT(source_id, external_key) DO UPDATE SET
                    last_seen_at = excluded.last_seen_at,
                    seen_count = sightings.seen_count + 1,
                    status = 'active',
                    content_hash = excluded.content_hash
                """,
                (
                    job_id,
                    source_id,
                    external_key,
                    source_job_id,
                    raw_url,
                    apply_url,
                    now_iso,
                    now_iso,
                    1 if is_repost else 0,
                    posted_at,
                    description_hash,
                    dedupe_confidence,
                ),
            )
            return job_id, is_new, is_repost

    def get_job(self, job_id: int) -> dict[str, Any] | None:
        with self.read_conn() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return dict(row) if row else None

    def list_jobs(
        self,
        *,
        state: str | None = None,
        limit: int = 50,
        min_worth_it: float | None = None,
    ) -> list[dict[str, Any]]:
        clauses = ["1=1"]
        params: list[Any] = []
        if state:
            clauses.append("pipeline_state = ?")
            params.append(state)
        if min_worth_it is not None:
            clauses.append("worth_it_score >= ?")
            params.append(min_worth_it)
        sql = f"""
            SELECT * FROM jobs
            WHERE {' AND '.join(clauses)}
            ORDER BY COALESCE(worth_it_score, -1) DESC, first_seen_at DESC
            LIMIT ?
        """
        params.append(limit)
        with self.read_conn() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def update_job_fields(self, job_id: int, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = utcnow_iso()
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = list(fields.values()) + [job_id]
        with self.write_tx() as conn:
            conn.execute(f"UPDATE jobs SET {cols} WHERE id = ?", vals)

    def cas_update_job(
        self,
        job_id: int,
        *,
        expected_state: str,
        expected_lease_owner: str | None = None,
        require_unexpired_lease: bool = False,
        **fields: Any,
    ) -> bool:
        """Atomic compare-and-swap update on jobs inside a single write_tx."""
        now_iso = utcnow_iso()
        fields["updated_at"] = now_iso
        cols = ", ".join(f"{k} = ?" for k in fields)
        where = ["id = ?", "pipeline_state = ?"]
        params: list[Any] = list(fields.values()) + [job_id, expected_state]
        if expected_lease_owner is not None:
            where.append("lease_owner = ?")
            params.append(expected_lease_owner)
        if require_unexpired_lease:
            where.append("(lease_expires_at IS NULL OR lease_expires_at >= ?)")
            params.append(now_iso)
        with self.write_tx() as conn:
            cur = conn.execute(
                f"UPDATE jobs SET {cols} WHERE {' AND '.join(where)}",
                params,
            )
            return cur.rowcount == 1

    def claim_jobs_for_state(
        self,
        *,
        from_state: str,
        to_state: str,
        lease_owner: str,
        limit: int = 8,
        lease_seconds: int = 600,
        order_by: str = "freshness_score DESC, first_seen_at DESC",
    ) -> list[dict[str, Any]]:
        """Atomically claim jobs via transactional lease so parallel workers never collide."""
        now = utcnow()
        now_iso = now.replace(microsecond=0).isoformat()
        exp_iso = (now + timedelta(seconds=lease_seconds)).replace(microsecond=0).isoformat()

        with self.write_tx() as conn:
            # First reclaim any expired leases in to_state
            conn.execute(
                """
                UPDATE jobs
                SET pipeline_state = ?, lease_owner = NULL, lease_expires_at = NULL, updated_at = ?
                WHERE pipeline_state = ? AND lease_expires_at IS NOT NULL AND lease_expires_at < ?
                """,
                (from_state, now_iso, to_state, now_iso),
            )
            rows = conn.execute(
                f"""
                SELECT * FROM jobs
                WHERE pipeline_state = ?
                  AND (next_action_at IS NULL OR next_action_at <= ?)
                  AND (lease_expires_at IS NULL OR lease_expires_at < ?)
                ORDER BY {order_by}
                LIMIT ?
                """,
                (from_state, now_iso, now_iso, limit),
            ).fetchall()

            claimed: list[dict[str, Any]] = []
            for row in rows:
                conn.execute(
                    """
                    UPDATE jobs
                    SET pipeline_state = ?,
                        lease_owner = ?,
                        lease_expires_at = ?,
                        attempts = attempts + 1,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (to_state, lease_owner, exp_iso, now_iso, row["id"]),
                )
                d = dict(row)
                d["pipeline_state"] = to_state
                d["lease_owner"] = lease_owner
                d["lease_expires_at"] = exp_iso
                claimed.append(d)
            return claimed

    # ------------------------------------------------------------------
    # Evaluations, Documents, Applications, Outreach, Outbox
    # ------------------------------------------------------------------
    def insert_evaluation(
        self,
        *,
        job_id: int,
        tier: str,
        rubric_version: str,
        profile_version: str,
        policy_version: str,
        model: str,
        input_hash: str,
        scores: dict[str, Any],
        fit_score: float,
        worth_it_score: float,
        scam_risk: int,
        ghost_risk: int,
        legitimacy_tier: str,
        verdict: str,
    ) -> int:
        with self.write_tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO evaluations(
                    job_id, tier, rubric_version, profile_version, policy_version, model,
                    input_hash, scores_json, fit_score, worth_it_score, scam_risk,
                    ghost_risk, legitimacy_tier, verdict, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    tier,
                    rubric_version,
                    profile_version,
                    policy_version,
                    model,
                    input_hash,
                    _json_dumps(scores),
                    fit_score,
                    worth_it_score,
                    scam_risk,
                    ghost_risk,
                    legitimacy_tier,
                    verdict,
                    utcnow_iso(),
                ),
            )
            return int(cur.lastrowid)

    def get_latest_evaluation(self, job_id: int, tier: str | None = None) -> dict[str, Any] | None:
        with self.read_conn() as conn:
            if tier:
                row = conn.execute(
                    "SELECT * FROM evaluations WHERE job_id = ? AND tier = ? ORDER BY created_at DESC LIMIT 1",
                    (job_id, tier),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM evaluations WHERE job_id = ? ORDER BY created_at DESC LIMIT 1",
                    (job_id,),
                ).fetchone()
            return dict(row) if row else None

    def insert_document(
        self,
        *,
        job_id: int,
        kind: str,
        content_hash: str,
        file_path: str,
        template_name: str = "student_ats_1p",
        application_id: int | None = None,
        qa_passed: bool = False,
        qa_report: dict[str, Any] | None = None,
    ) -> int:
        with self.write_tx() as conn:
            ver_row = conn.execute(
                "SELECT COALESCE(MAX(version), 0) AS v FROM documents WHERE job_id = ? AND kind = ?",
                (job_id, kind),
            ).fetchone()
            next_ver = int(ver_row["v"]) + 1 if ver_row else 1
            cur = conn.execute(
                """
                INSERT INTO documents(
                    job_id, application_id, kind, version, template_name,
                    content_hash, file_path, qa_passed, qa_report_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    application_id,
                    kind,
                    next_ver,
                    template_name,
                    content_hash,
                    file_path,
                    1 if qa_passed else 0,
                    _json_dumps(qa_report or {}),
                    utcnow_iso(),
                ),
            )
            return int(cur.lastrowid)

    def get_latest_document(self, job_id: int, kind: str) -> dict[str, Any] | None:
        with self.read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM documents WHERE job_id = ? AND kind = ? ORDER BY version DESC LIMIT 1",
                (job_id, kind),
            ).fetchone()
            return dict(row) if row else None

    def create_or_get_application(
        self,
        *,
        job_id: int,
        idempotency_key: str,
        autonomy_mode: str,
        submission_tier: str,
        adapter_name: str,
        status: str,
        cv_document_id: int | None = None,
        cover_document_id: int | None = None,
        docx_document_id: int | None = None,
        tailoring_plan: dict[str, Any] | None = None,
        answers: dict[str, Any] | None = None,
        policy_version: str = "",
        profile_version: str = "",
        rubric_version: str = "",
        template_version: str = "student_ats_1p",
    ) -> tuple[int, bool]:
        now_iso = utcnow_iso()
        with self.write_tx() as conn:
            existing = conn.execute(
                "SELECT id FROM applications WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
            if existing:
                return int(existing["id"]), False
            cur = conn.execute(
                """
                INSERT INTO applications(
                    job_id, idempotency_key, autonomy_mode, submission_tier, adapter_name,
                    status, cv_document_id, cover_document_id, docx_document_id,
                    tailoring_plan_json, answers_json, policy_version, profile_version,
                    rubric_version, template_version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    idempotency_key,
                    autonomy_mode,
                    submission_tier,
                    adapter_name,
                    status,
                    cv_document_id,
                    cover_document_id,
                    docx_document_id,
                    _json_dumps(tailoring_plan) if tailoring_plan is not None else None,
                    _json_dumps(answers) if answers is not None else None,
                    policy_version,
                    profile_version,
                    rubric_version,
                    template_version,
                    now_iso,
                    now_iso,
                ),
            )
            return int(cur.lastrowid), True

    def get_application(self, app_id: int) -> dict[str, Any] | None:
        with self.read_conn() as conn:
            row = conn.execute("SELECT * FROM applications WHERE id = ?", (app_id,)).fetchone()
            return dict(row) if row else None

    def get_application_for_job(self, job_id: int) -> dict[str, Any] | None:
        with self.read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM applications WHERE job_id = ? ORDER BY created_at DESC LIMIT 1",
                (job_id,),
            ).fetchone()
            return dict(row) if row else None

    def update_application(self, app_id: int, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = utcnow_iso()
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = list(fields.values()) + [app_id]
        with self.write_tx() as conn:
            conn.execute(f"UPDATE applications SET {cols} WHERE id = ?", vals)

    def count_company_applications_since(self, company_norm: str, days: int = 30) -> int:
        cutoff = (utcnow() - timedelta(days=days)).replace(microsecond=0).isoformat()
        with self.read_conn() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS c
                FROM applications a
                JOIN jobs j ON j.id = a.job_id
                WHERE j.company_norm = ?
                  AND a.status IN ('submitted', 'submitting', 'outcome_unknown', 'interview', 'offer')
                  AND a.created_at >= ?
                """,
                (company_norm, cutoff),
            ).fetchone()
            return int(row["c"]) if row else 0

    def count_submissions_today(self, tz_name: str = "UTC") -> int:
        try:
            tz = ZoneInfo(tz_name)
        except Exception:
            tz = timezone.utc
        local_midnight = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
        utc_cutoff = local_midnight.astimezone(timezone.utc).replace(microsecond=0).isoformat()
        with self.read_conn() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS c
                FROM applications
                WHERE status IN ('submitted', 'submitting', 'outcome_unknown')
                  AND COALESCE(submitted_at, updated_at) >= ?
                """,
                (utc_cutoff,),
            ).fetchone()
            return int(row["c"]) if row else 0

    def enqueue_outbox(
        self,
        *,
        dedupe_key: str,
        channel: str,
        severity: str,
        title: str,
        body: str,
        job_id: int | None = None,
        application_id: int | None = None,
        attachments: list[str] | None = None,
    ) -> int | None:
        """Insert an outbox message idempotently (returns None if already enqueued)."""
        with self.write_tx() as conn:
            existing = conn.execute(
                "SELECT id FROM outbox WHERE dedupe_key = ?", (dedupe_key,)
            ).fetchone()
            if existing:
                return None
            cur = conn.execute(
                """
                INSERT INTO outbox(
                    dedupe_key, channel, severity, job_id, application_id,
                    title, body, attachments_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    dedupe_key,
                    channel,
                    severity,
                    job_id,
                    application_id,
                    title,
                    body,
                    _json_dumps(attachments or []),
                    utcnow_iso(),
                ),
            )
            return int(cur.lastrowid)

    def fetch_unsent_outbox(self, limit: int = 20) -> list[dict[str, Any]]:
        with self.read_conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM outbox
                WHERE sent_at IS NULL AND (error_text IS NULL OR error_text = '')
                ORDER BY created_at ASC LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def mark_outbox_sent(self, outbox_id: int, error_text: str | None = None) -> None:
        with self.write_tx() as conn:
            if error_text is None:
                conn.execute(
                    "UPDATE outbox SET sent_at = ?, error_text = NULL WHERE id = ?",
                    (utcnow_iso(), outbox_id),
                )
            else:
                conn.execute(
                    "UPDATE outbox SET error_text = ? WHERE id = ?",
                    (error_text, outbox_id),
                )

    def create_outreach(
        self,
        *,
        job_id: int,
        body: str,
        subject: str = "",
        channel: str = "email",
        recipient_role: str = "hiring_manager",
        recipient_name: str | None = None,
        recipient_contact: str | None = None,
        application_id: int | None = None,
        idempotency_key: str | None = None,
    ) -> int:
        now_iso = utcnow_iso()
        with self.write_tx() as conn:
            if idempotency_key:
                existing = conn.execute(
                    "SELECT id FROM outreach WHERE idempotency_key = ?", (idempotency_key,)
                ).fetchone()
                if existing:
                    return int(existing["id"])
            cur = conn.execute(
                """
                INSERT INTO outreach(
                    job_id, application_id, channel, recipient_role, recipient_name,
                    recipient_contact, subject, body, idempotency_key, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    application_id,
                    channel,
                    recipient_role,
                    recipient_name,
                    recipient_contact,
                    subject,
                    body,
                    idempotency_key,
                    now_iso,
                    now_iso,
                ),
            )
            return int(cur.lastrowid)

    def backup_to(self, dest_path: Path | str) -> Path:
        """Consistent online SQLite backup safe under WAL."""
        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        src = self.connect()
        dst = sqlite3.connect(str(dest))
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        return dest

    def queue_counts(self) -> dict[str, int]:
        with self.read_conn() as conn:
            rows = conn.execute(
                "SELECT pipeline_state, COUNT(*) AS c FROM jobs GROUP BY pipeline_state"
            ).fetchall()
            return {r["pipeline_state"]: int(r["c"]) for r in rows}
