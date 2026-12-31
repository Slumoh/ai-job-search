"""Optional low-volume JobSpy wrapper (degrades cleanly if not installed)."""

from __future__ import annotations

import hashlib
import logging
import math
from typing import Any

from jobsearch.canonical import extract_ats_identity
from jobsearch.ingest.base import (
    BaseSource,
    detect_remote_mode,
    safe_float,
    strip_html,
    to_iso,
)
from jobsearch.models import RawJob, RemoteMode

logger = logging.getLogger(__name__)

_PERIOD_MAP = {
    "hour": "hourly",
    "hourly": "hourly",
    "day": "daily",
    "daily": "daily",
    "week": "weekly",
    "weekly": "weekly",
    "month": "monthly",
    "monthly": "monthly",
    "year": "yearly",
    "yearly": "yearly",
    "annual": "yearly",
}


def _clean_value(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, float) and math.isnan(value):  # NaN
        return None
    return value


class JobSpySource(BaseSource):
    kind = "jobspy"

    def _scrape(self, scrape_jobs: Any, query: str) -> list[dict[str, Any]]:
        sites = self.config.get("sites") or ["seek", "indeed"]
        if isinstance(sites, str):
            sites = [sites]
        kwargs: dict[str, Any] = {
            "site_name": list(sites),
            "search_term": query or "",
            "location": self.config.get("location", ""),
            "results_wanted": int(self.config.get("results_wanted") or 15),
            "hours_old": int(self.config.get("hours_old") or 48),
        }
        if self.config.get("country_indeed"):
            kwargs["country_indeed"] = str(self.config["country_indeed"])
        try:
            result = scrape_jobs(**kwargs)
        except TypeError:
            kwargs.pop("country_indeed", None)
            result = scrape_jobs(**kwargs)
        if result is None:
            return []
        if hasattr(result, "to_dict"):
            try:
                return [dict(r) for r in result.to_dict("records")]
            except Exception:
                return []
        if isinstance(result, list):
            return [r for r in result if isinstance(r, dict)]
        return []

    def fetch(self) -> list[RawJob]:
        try:
            from jobspy import scrape_jobs  # type: ignore
        except Exception as exc:
            logger.info("python-jobspy not installed; skipping jobspy source (%s)", exc)
            return []

        queries = self.config.get("queries") or []
        if isinstance(queries, str):
            queries = [queries]
        if not queries:
            queries = [""]

        jobs: list[RawJob] = []
        seen: set[str] = set()
        for query in queries:
            try:
                records = self._scrape(scrape_jobs, str(query))
            except Exception as exc:
                logger.warning("jobspy scrape failed for %r: %s", query, exc)
                continue
            for row in records:
                title = str(_clean_value(row.get("title")) or "").strip()
                if not title:
                    continue
                job_url = str(
                    _clean_value(row.get("job_url"))
                    or _clean_value(row.get("job_url_direct"))
                    or ""
                ).strip()
                apply_url = str(
                    _clean_value(row.get("job_url_direct"))
                    or _clean_value(row.get("job_url"))
                    or job_url
                ).strip()
                if not job_url and not apply_url:
                    continue
                site = str(_clean_value(row.get("site")) or "jobspy")
                row_id = _clean_value(row.get("id"))
                external_id = (
                    f"{site}:{row_id}"
                    if row_id is not None and str(row_id).strip()
                    else f"{site}:{hashlib.sha256((job_url or apply_url).encode()).hexdigest()[:20]}"
                )
                if external_id in seen:
                    continue
                seen.add(external_id)
                company = str(_clean_value(row.get("company")) or "Unknown").strip()
                location = str(_clean_value(row.get("location")) or "").strip()
                description = str(_clean_value(row.get("description")) or "")
                is_remote = bool(_clean_value(row.get("is_remote")) or False)
                remote_mode = (
                    RemoteMode.REMOTE
                    if is_remote
                    else detect_remote_mode(location, title)
                )
                interval = _clean_value(row.get("interval"))
                salary_period = (
                    _PERIOD_MAP.get(str(interval).lower(), str(interval))
                    if interval
                    else None
                )
                vendor, ats_slug, ats_job_id = extract_ats_identity(apply_url or job_url)
                if not vendor:
                    vendor, ats_slug, ats_job_id = extract_ats_identity(job_url)
                raw_payload = {
                    str(k): (
                        None
                        if v is None or (isinstance(v, float) and math.isnan(v))
                        else v
                    )
                    for k, v in row.items()
                }
                jobs.append(
                    RawJob(
                        source_id=self.source_id,
                        source_kind=self.kind,
                        external_id=external_id,
                        url=job_url or apply_url,
                        apply_url=apply_url or job_url,
                        title=title,
                        company=company,
                        location=location,
                        remote_mode=remote_mode,
                        employment_type=(
                            str(_clean_value(row.get("job_type")))
                            if _clean_value(row.get("job_type"))
                            else None
                        ),
                        salary_min=safe_float(_clean_value(row.get("min_amount"))),
                        salary_max=safe_float(_clean_value(row.get("max_amount"))),
                        salary_currency=(
                            str(_clean_value(row.get("currency")))
                            if _clean_value(row.get("currency"))
                            else None
                        ),
                        salary_period=salary_period,
                        posted_at=to_iso(_clean_value(row.get("date_posted"))),
                        description_text=strip_html(description),
                        ats_vendor=vendor,
                        ats_slug=ats_slug,
                        ats_job_id=ats_job_id,
                        is_direct_employer=False,
                        raw_payload=raw_payload,
                    )
                )
        return jobs


JobSpyAdapter = JobSpySource
