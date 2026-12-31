"""freehire.dev public API ingestion (/api/v1/jobs/search and optional /jobs/changes)."""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any
from urllib.parse import urlsplit

from jobsearch.canonical import extract_ats_identity
from jobsearch.ingest.base import (
    BaseSource,
    SourceError,
    detect_remote_mode,
    safe_float,
    strip_html,
    to_iso,
)
from jobsearch.models import RawJob, RemoteMode

logger = logging.getLogger(__name__)


def _extract_items(payload: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)], {}
    if not isinstance(payload, dict):
        return [], {}
    meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
    data = payload.get("data")
    if isinstance(data, dict):
        # Some changes endpoints wrap items in data.items / data.jobs.
        for key in ("items", "jobs", "changes", "results"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)], meta
    for key in ("jobs", "items", "results", "changes"):
        if isinstance(payload.get(key), list):
            return [x for x in payload[key] if isinstance(x, dict)], meta
    return [], meta


class FreehireSource(BaseSource):
    kind = "freehire"

    def _base_url(self) -> str:
        base = str(
            self.config.get("base_url")
            or self.config.get("api_base")
            or "https://freehire.dev/api/v1"
        ).strip().rstrip("/")
        if not urlsplit(base).path or urlsplit(base).path == "/":
            base = f"{base}/api/v1"
        return base

    def _queries(self) -> list[str]:
        queries = self.config.get("queries")
        if isinstance(queries, list) and queries:
            return [str(q) for q in queries if str(q).strip()]
        search_queries = self.config.get("search_queries")
        if isinstance(search_queries, list) and search_queries:
            return [str(q) for q in search_queries if str(q).strip()]
        if isinstance(search_queries, dict):
            out: list[str] = []
            for values in search_queries.values():
                if isinstance(values, list):
                    out.extend(str(v) for v in values if str(v).strip())
            if out:
                return out
        return [""]

    def _parse_job(self, item: dict[str, Any]) -> RawJob | None:
        if item.get("closed_at") or str(item.get("status") or "").lower() in (
            "closed",
            "deleted",
        ):
            return None
        slug = str(
            item.get("public_slug")
            or item.get("slug")
            or item.get("id")
            or ""
        ).strip()
        title = str(item.get("title") or "").strip()
        if not title:
            return None
        company = str(
            item.get("company")
            or item.get("company_name")
            or item.get("companyName")
            or item.get("company_slug")
            or "Unknown"
        ).strip()
        location = item.get("location")
        if isinstance(location, dict):
            location = ", ".join(
                str(location.get(k) or "")
                for k in ("city", "region", "country")
                if location.get(k)
            )
        location = str(location or "").strip()
        if not location and item.get("cities"):
            location = ", ".join(str(c) for c in item["cities"] if c)
        url = str(item.get("url") or item.get("apply_url") or "").strip()
        if not url and slug:
            url = f"https://freehire.dev/jobs/{slug}"
        if not url:
            return None
        apply_url = str(item.get("apply_url") or item.get("application_url") or url)
        external_id = slug or str(
            item.get("external_id") or hashlib.sha256(url.encode()).hexdigest()[:20]
        )

        enrichment = item.get("enrichment")
        if not isinstance(enrichment, dict):
            enrichment = {}
        work_mode = str(item.get("work_mode") or "").strip().lower()
        if work_mode == "hybrid":
            remote_mode = RemoteMode.HYBRID
        elif work_mode == "remote":
            remote_mode = RemoteMode.REMOTE
        elif work_mode == "onsite":
            remote_mode = RemoteMode.ONSITE
        else:
            remote_mode = detect_remote_mode(location, title, work_mode)

        salary_min = safe_float(
            enrichment.get("salary_min", item.get("salary_min"))
        )
        salary_max = safe_float(
            enrichment.get("salary_max", item.get("salary_max"))
        )
        salary_currency = (
            enrichment.get("salary_currency")
            or item.get("salary_currency")
            or None
        )
        salary_period = (
            enrichment.get("salary_period")
            or item.get("salary_period")
            or item.get("salary_interval")
        )
        employment_type = (
            enrichment.get("employment_type")
            or item.get("employment_type")
            or None
        )
        seniority = enrichment.get("seniority") or item.get("seniority") or None

        description_html = item.get("description") or item.get("description_html") or ""
        description_text = item.get("description_text")
        if description_text:
            description_text = strip_html(str(description_text))
        else:
            description_text = strip_html(str(description_html or ""))

        skills: list[str] = []
        raw_skills = item.get("skills")
        if isinstance(raw_skills, list):
            skills = [str(s) for s in raw_skills if s]
        elif isinstance(raw_skills, dict):
            skills = [str(k) for k, v in raw_skills.items() if v]

        vendor, ats_slug, ats_job_id = extract_ats_identity(apply_url)
        if not vendor:
            vendor, ats_slug, ats_job_id = extract_ats_identity(url)

        posted = (
            item.get("posted_at")
            or item.get("published_at")
            or item.get("created_at")
        )

        return RawJob(
            source_id=self.source_id,
            source_kind=self.kind,
            external_id=external_id,
            url=url,
            apply_url=apply_url,
            title=title,
            company=company,
            location=location,
            remote_mode=remote_mode,
            employment_type=str(employment_type) if employment_type else None,
            seniority=str(seniority) if seniority else None,
            salary_min=salary_min,
            salary_max=salary_max,
            salary_currency=str(salary_currency) if salary_currency else None,
            salary_period=str(salary_period) if salary_period else None,
            posted_at=to_iso(posted),
            description_html=str(description_html) if description_html else None,
            description_text=description_text,
            skills=skills,
            ats_vendor=vendor,
            ats_slug=ats_slug,
            ats_job_id=ats_job_id,
            is_direct_employer=False,
            raw_payload=item,
        )

    def fetch(self) -> list[RawJob]:
        base = self._base_url()
        limit = int(self.config.get("limit") or 50)
        countries = self.config.get("countries") or []
        posted_within_days = (
            self.config.get("posted_within_days")
            or self.config.get("jobage")
            or self.config.get("max_age_days")
        )
        work_mode = self.config.get("work_mode")
        jobs: list[RawJob] = []
        seen: set[str] = set()

        # Incremental changes endpoint (cursor-based when available). The public
        # freehire.dev API is search + detail only, so this legacy supplement is
        # opt-in rather than hitting a nonexistent endpoint on every scan.
        since: str | None = None
        if self.store is not None:
            try:
                source = self.store.get_source(self.source_id)
                if source and source.get("cursor_json"):
                    cursor = json.loads(source["cursor_json"]) or {}
                    since = cursor.get("changes_since") or cursor.get("last_changes_at")
            except Exception:
                since = None
        if self.config.get("include_changes", False):
            try:
                params: list[tuple[str, str]] = [("limit", str(limit))]
                if since:
                    params.append(("since", str(since)))
                for country in countries if isinstance(countries, list) else []:
                    if country:
                        params.append(("countries", str(country).lower()))
                changes_resp = self.fetcher.get(
                    f"{base}/jobs/changes",
                    params=params,
                    headers={"Accept": "application/json"},
                )
                changes_payload = changes_resp.json()
                change_items, _ = _extract_items(changes_payload)
                for item in change_items:
                    if isinstance(item.get("job"), dict):
                        item = dict(item["job"])
                    parsed = self._parse_job(item)
                    if parsed and parsed.external_id not in seen:
                        seen.add(parsed.external_id)
                        jobs.append(parsed)
            except Exception as exc:
                # Changes feed is a best-effort supplement to search.
                logger.debug("freehire changes fetch failed: %s", exc)

        for query in self._queries():
            params: list[tuple[str, str]] = []
            if query:
                params.append(("q", query))
            params.append(("limit", str(limit)))
            params.append(("offset", "0"))
            params.append(("semantic_ratio", "0"))
            if posted_within_days:
                params.append(("posted_within_days", str(int(posted_within_days))))
            if work_mode:
                params.append(("work_mode", str(work_mode).lower()))
            if isinstance(countries, list):
                for country in countries:
                    if country:
                        params.append(("countries", str(country).lower()))
            response = self.fetcher.get(
                f"{base}/jobs/search",
                params=params,
                headers={"Accept": "application/json"},
            )
            try:
                payload = response.json()
            except Exception as exc:
                raise SourceError(f"freehire invalid JSON: {exc}") from exc
            items, _meta = _extract_items(payload)
            for item in items:
                parsed = self._parse_job(item)
                if parsed and parsed.external_id not in seen:
                    seen.add(parsed.external_id)
                    jobs.append(parsed)

        # Track latest update timestamp for incremental changes next run.
        latest: str | None = since
        for job in jobs:
            raws = job.raw_payload or {}
            candidate = (
                raws.get("updated_at")
                or raws.get("created_at")
                or raws.get("posted_at")
            )
            if candidate and (latest is None or str(candidate) > str(latest)):
                latest = str(candidate)
        self.next_cursor = {"changes_since": latest} if latest else None
        return jobs


FreehireAdapter = FreehireSource
FreeHireSource = FreehireSource
