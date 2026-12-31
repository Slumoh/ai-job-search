"""Ashby public job board API ingestion."""

from __future__ import annotations

import logging
from typing import Any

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


def _extract_ashby_salary(item: dict[str, Any]) -> dict[str, Any]:
    comp = item.get("compensation")
    if not isinstance(comp, dict):
        comp = {}
    summary = comp.get("compensationTierSummary") or item.get("compensationSummary")
    out: dict[str, Any] = {
        "salary_min": None,
        "salary_max": None,
        "salary_currency": None,
        "salary_period": None,
    }
    tiers = comp.get("compensationTiers")
    if isinstance(tiers, list):
        for tier in tiers:
            if not isinstance(tier, dict):
                continue
            for component in tier.get("components") or []:
                if not isinstance(component, dict):
                    continue
                if "salary" in str(component.get("compensationType", "")).lower() or (
                    "salary" in str(component.get("summary", "")).lower()
                ):
                    out["salary_min"] = out["salary_min"] or safe_float(
                        component.get("minValue") or component.get("min")
                    )
                    out["salary_max"] = out["salary_max"] or safe_float(
                        component.get("maxValue") or component.get("max")
                    )
                    out["salary_currency"] = out["salary_currency"] or component.get(
                        "currencyCode"
                    )
                    out["salary_period"] = out["salary_period"] or component.get("interval")
    if not out["salary_currency"] and isinstance(summary, str) and "$" in summary:
        out["salary_currency"] = "USD"
    return out


class AshbySource(BaseSource):
    kind = "ashby"

    def _boards(self) -> list[dict[str, Any]]:
        boards = self.config.get("boards")
        if isinstance(boards, list) and boards:
            merged = {k: v for k, v in self.config.items() if k != "boards"}
            out = []
            for board in boards:
                if isinstance(board, str):
                    board = {"slug": board}
                if isinstance(board, dict) and board.get("slug"):
                    b = dict(merged)
                    b.update(board)
                    out.append(b)
            return out
        if self.config.get("slug"):
            return [self.config]
        return []

    def fetch(self) -> list[RawJob]:
        jobs: list[RawJob] = []
        for board in self._boards():
            slug = str(board.get("slug") or "").strip()
            if not slug:
                continue
            company = str(board.get("company") or self.config.get("company") or slug)
            api_base = str(
                board.get("api_base") or "https://api.ashbyhq.com"
            ).rstrip("/")
            url = f"{api_base}/posting-api/job-board/{slug}?includeCompensation=true"
            response = self.fetcher.get(
                url,
                headers={"Accept": "application/json"},
            )
            try:
                payload = response.json()
            except Exception as exc:
                raise SourceError(f"Ashby invalid JSON for {slug}: {exc}") from exc
            raw_jobs = payload.get("jobs", []) if isinstance(payload, dict) else payload
            if not isinstance(raw_jobs, list):
                raw_jobs = []

            for item in raw_jobs:
                if not isinstance(item, dict):
                    continue
                job_id = item.get("id")
                if job_id is None:
                    continue
                external_id = str(job_id)
                title = str(item.get("title") or "").strip()
                if not title:
                    continue
                location = item.get("location")
                if isinstance(location, dict):
                    location = location.get("location") or location.get("name") or ""
                location = str(location or "").strip()
                if not location:
                    secondary = item.get("secondaryLocations")
                    if isinstance(secondary, list) and secondary:
                        first = secondary[0]
                        if isinstance(first, dict):
                            location = str(
                                first.get("location") or first.get("name") or ""
                            ).strip()
                        else:
                            location = str(first).strip()
                job_url = (
                    item.get("jobUrl")
                    or item.get("url")
                    or f"https://jobs.ashbyhq.com/{slug}/{external_id}"
                )
                apply_url = item.get("applyUrl") or job_url
                description_html = item.get("descriptionHtml")
                description_plain = item.get("descriptionPlain") or item.get("description")
                if isinstance(description_plain, str) and "<" in description_plain and not description_html:
                    description_text = strip_html(description_plain)
                    description_html = description_plain
                elif description_plain:
                    description_text = strip_html(str(description_plain))
                else:
                    description_text = strip_html(description_html)
                html = str(description_html) if description_html else ""
                remote_mode = detect_remote_mode(location, title)
                if item.get("isRemote") is True and remote_mode == RemoteMode.UNKNOWN:
                    remote_mode = RemoteMode.REMOTE
                if item.get("isRemote") is True and remote_mode == RemoteMode.ONSITE:
                    remote_mode = RemoteMode.REMOTE

                salary = _extract_ashby_salary(item)
                employment_type = item.get("employmentType")
                if isinstance(employment_type, list):
                    employment_type = ", ".join(str(x) for x in employment_type)

                skills: list[str] = []
                for key in ("skills", "tags"):
                    val = item.get(key)
                    if isinstance(val, list):
                        skills = [str(x) for x in val if x]
                        break

                jobs.append(
                    RawJob(
                        source_id=self.source_id,
                        source_kind=self.kind,
                        external_id=external_id,
                        url=str(job_url),
                        apply_url=str(apply_url),
                        title=title,
                        company=company,
                        location=location,
                        remote_mode=remote_mode,
                        employment_type=str(employment_type) if employment_type else None,
                        posted_at=to_iso(item.get("publishedAt") or item.get("published_at")),
                        description_html=html or None,
                        description_text=description_text,
                        skills=skills,
                        ats_vendor="ashby",
                        ats_slug=slug.lower(),
                        ats_job_id=external_id,
                        is_direct_employer=True,
                        salary_min=salary["salary_min"],
                        salary_max=salary["salary_max"],
                        salary_currency=salary["salary_currency"],
                        salary_period=salary["salary_period"],
                        raw_payload=item,
                    )
                )
        return jobs


AshbyAdapter = AshbySource
