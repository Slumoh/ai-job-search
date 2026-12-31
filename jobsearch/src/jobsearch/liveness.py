"""Job URL liveness checking: HTTP 404/410, soft-404 markers and Workday redirects."""

from __future__ import annotations

import logging
import os
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin

import httpx

if TYPE_CHECKING:  # pragma: no cover
    from jobsearch.db.store import JobStore

logger = logging.getLogger(__name__)

DEFAULT_USER_AGENT = "HermesJobSearch/0.1 (personal-job-search; contact=local)"

# Patterns that indicate a closed/filled job even when HTTP status is 200.
_CLOSED_MARKERS: tuple[tuple[str, str], ...] = (
    ("job is no longer available", "closed"),
    ("this job is no longer available", "closed"),
    ("job no longer available", "closed"),
    ("the job you are trying to view is no longer available", "closed"),
    ("position has been filled", "closed"),
    ("position is filled", "closed"),
    ("this position has been filled", "closed"),
    ("no longer accepting applications", "closed"),
    ("we are no longer accepting applications", "closed"),
    ("this posting is no longer accepting", "closed"),
    ("this position is no longer open", "closed"),
    ("this role is no longer open", "closed"),
    ("this position has been closed", "closed"),
    ("position is no longer available", "closed"),
    ("this position is no longer available", "closed"),
    ("vacancy has been filled", "closed"),
    ("role has been filled", "closed"),
    ("job has been closed", "closed"),
    ("this job has been closed", "closed"),
    ("applications are closed", "closed"),
    ("applications have closed", "closed"),
    ("applications for this position are closed", "closed"),
    ("vacancy is closed", "closed"),
    ("this job is closed", "closed"),
    ("this job posting is no longer active", "closed"),
    ("this job does not exist", "closed"),
    ("no longer exists", "closed"),
    ("this job is no longer accepting applications", "closed"),
    ("the job posting you are looking for does not exist", "closed"),
    ("job posting not found", "closed"),
    ("job not found", "closed"),
    ("position not found", "closed"),
    ("job has expired", "expired"),
    ("this job has expired", "expired"),
    ("this posting has expired", "expired"),
    ("listing has expired", "expired"),
    ("job listing has expired", "expired"),
    ("the job has expired", "expired"),
    ("position has expired", "expired"),
    ("vacancy has expired", "expired"),
)

_WORKDAY_ERROR_HINTS = (
    "jobnotfound",
    "job-not-found",
    "job_not_found",
    "/error",
    "not-found",
    "pagenotfound",
)

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")

_MAX_REDIRECT_HOPS = 5
_REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})
_LIVENESS_STATES = (
    "new",
    "t1_pending",
    "t2_pending",
    "verify_first",
    "tailor_pending",
    "draft_ready",
    "awaiting_approval",
)


def _normalize_body_text(text: str) -> str:
    s = _TAG_RE.sub(" ", text or "")
    s = _WS_RE.sub(" ", s).lower()
    return s


def _check_workday_redirect(original_url: str, final_url: str) -> str | None:
    try:
        orig = httpx.URL(original_url)
        final = httpx.URL(final_url)
    except Exception:
        return None
    orig_host = (orig.host or "").lower()
    final_host = (final.host or "").lower()
    if "myworkdayjobs.com" not in orig_host:
        return None
    orig_path = (orig.path or "").lower()
    final_path = (final.path or "").lower()
    if "/job/" in orig_path and "/job/" not in final_path:
        return "workday_empty_job_redirect"
    if any(hint in final_path for hint in _WORKDAY_ERROR_HINTS):
        return "workday_error_redirect"
    if "myworkdayjobs.com" in final_host and any(
        hint in final_path for hint in _WORKDAY_ERROR_HINTS
    ):
        return "workday_error_redirect"
    return None


def _detect_soft_close(body: str) -> tuple[str, str] | None:
    text = _normalize_body_text(body)
    if not text:
        return None
    for marker, status in _CLOSED_MARKERS:
        if marker in text:
            return status, f"soft_404:{marker.replace(' ', '_')}"
    return None


def check_url_liveness(
    url: str,
    *,
    client: httpx.Client | None = None,
    timeout_s: float = 10.0,
    allow_local: bool | None = None,
) -> tuple[str, str]:
    """Check whether a job URL is still live.

    Returns ``(status, reason)`` where ``status`` is one of:
    ``active | closed | expired | 404 | error``.
    """
    if not url or not str(url).strip():
        return "error", "empty_url"

    # SSRF guard. Local/private URLs are permitted only via explicit opt-in or
    # env (for local unit tests), never automatically because a client is passed.
    if allow_local is None:
        allow_local = os.environ.get("JOBSEARCH_ALLOW_LOCAL_URLS", "").lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
    else:
        allow_local = bool(allow_local)
    try:
        from jobsearch.ingest.base import UnsafeUrlError, validate_url
    except Exception as exc:
        logger.error("URL validator unavailable: %s", exc)
        return "error", f"validator_error: {type(exc).__name__}: {exc}"

    try:
        current_url = validate_url(str(url), allow_local=allow_local)
    except UnsafeUrlError as exc:
        return "error", f"blocked_url: {exc}"
    except Exception as exc:
        return "error", f"validator_error: {type(exc).__name__}: {exc}"

    owns_client = client is None
    if client is None:
        client = httpx.Client(
            follow_redirects=False,
            timeout=timeout_s,
            headers={"User-Agent": DEFAULT_USER_AGENT, "Accept": "text/html,*/*"},
        )

    response: httpx.Response | None = None
    try:
        for hop in range(_MAX_REDIRECT_HOPS + 1):
            response = client.get(
                current_url,
                timeout=timeout_s,
                follow_redirects=False,
                headers={"User-Agent": DEFAULT_USER_AGENT, "Accept": "text/html,*/*"},
            )
            if response.status_code not in _REDIRECT_STATUS_CODES:
                break
            location = response.headers.get("location")
            if not location:
                break
            if hop >= _MAX_REDIRECT_HOPS:
                return "error", "too_many_redirects"
            next_url = urljoin(current_url, location)
            try:
                current_url = validate_url(next_url, allow_local=allow_local)
            except UnsafeUrlError as exc:
                return "error", f"blocked_url: {exc}"
            except Exception as exc:
                return "error", f"validator_error: {type(exc).__name__}: {exc}"
    except httpx.TimeoutException:
        return "error", "timeout"
    except httpx.HTTPError as exc:
        return "error", f"http_error: {type(exc).__name__}: {exc}"
    except Exception as exc:  # pragma: no cover - defensive
        return "error", f"{type(exc).__name__}: {exc}"
    finally:
        if owns_client:
            client.close()

    if response is None:  # pragma: no cover - defensive
        return "error", "no_response"

    status_code = response.status_code
    if status_code == 404:
        return "404", "http_404"
    if status_code == 410:
        return "expired", "http_410"
    if status_code == 429:
        return "error", "http_429"
    if status_code >= 500:
        return "error", f"http_{status_code}"
    if status_code >= 400:
        return "error", f"http_{status_code}"

    final_url = current_url
    wd_reason = _check_workday_redirect(str(url), final_url)
    if wd_reason:
        return "closed", wd_reason

    try:
        body = response.text
    except Exception:
        body = ""
    soft = _detect_soft_close(body)
    if soft:
        return soft

    return "active", "ok"


def check_active_jobs_liveness(
    store: JobStore,
    *,
    limit: int = 40,
    timeout_s: float = 10.0,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Check liveness for active jobs and expire closed ones in the store."""
    from jobsearch.db.store import utcnow_iso

    now = utcnow_iso()
    placeholders = ", ".join("?" for _ in _LIVENESS_STATES)
    with store.read_conn() as conn:
        rows = conn.execute(
            f"""
            SELECT * FROM jobs
            WHERE pipeline_state IN ({placeholders})
              AND (lease_owner IS NULL OR lease_expires_at < ?)
            ORDER BY COALESCE(worth_it_score, -1) DESC, first_seen_at DESC
            LIMIT ?
            """,
            (*_LIVENESS_STATES, now, int(limit)),
        ).fetchall()
    jobs = [dict(r) for r in rows]

    summary: dict[str, Any] = {
        "checked": 0,
        "active": 0,
        "closed": 0,
        "expired": 0,
        "not_found": 0,
        "errors": 0,
        "updated": 0,
        "results": [],
    }

    for job in jobs:
        url = job.get("apply_url") or job.get("canonical_url") or job.get("url") or ""
        if not url:
            continue
        status, reason = check_url_liveness(url, client=client, timeout_s=timeout_s)
        summary["checked"] += 1
        item = {
            "job_id": int(job["id"]),
            "url": url,
            "status": status,
            "reason": reason,
        }
        summary["results"].append(item)

        if status == "active":
            summary["active"] += 1
            continue
        if status == "error":
            summary["errors"] += 1
            continue
        if status == "404":
            summary["not_found"] += 1
        elif status == "expired":
            summary["expired"] += 1
        else:
            summary["closed"] += 1

        # Mark the job expired and close its active sightings, but only when it
        # still has no active/unexpired lease (an in-flight worker must never
        # have its job switched to expired mid-run).
        update_now = utcnow_iso()
        updated = False
        with store.write_tx() as conn:
            cur = conn.execute(
                f"""
                UPDATE jobs
                SET pipeline_state = 'expired',
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    updated_at = ?
                WHERE id = ?
                  AND pipeline_state IN ({placeholders})
                  AND (lease_owner IS NULL OR lease_expires_at < ?)
                """,
                (update_now, int(job["id"]), *_LIVENESS_STATES, update_now),
            )
            updated = cur.rowcount == 1
            if updated:
                conn.execute(
                    """
                    UPDATE sightings
                    SET status = 'closed'
                    WHERE job_id = ? AND status = 'active'
                    """,
                    (int(job["id"]),),
                )
        if not updated:
            continue
        summary["updated"] += 1
        try:
            store.log_event(
                "liveness.closed",
                job_id=int(job["id"]),
                payload={"status": status, "reason": reason, "url": url},
            )
        except Exception:  # pragma: no cover - audit should never break liveness
            logger.warning("failed to log liveness event for job %s", job.get("id"))

    return summary
