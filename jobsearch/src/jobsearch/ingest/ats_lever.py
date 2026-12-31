"""Lever public postings API ingestion (US + EU)."""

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
from jobsearch.models import RawJob

logger = logging.getLogger(__name__)


class LeverSource(BaseSource):
    kind = "lever"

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
            region = str(board.get("region") or "").lower()
            api_base = board.get("api_base")
            if not api_base:
                api_base = (
                    "https://api.eu.lever.co" if region in ("eu", "europe") else "https://api.lever.co"
                )
            url = f"{str(api_base).rstrip('/')}/v0/postings/{slug}?mode=json"
            response = self.fetcher.get(url, headers={"Accept": "application/json"})
            try:
                payload = response.json()
            except Exception as exc:
                raise SourceError(f"Lever invalid JSON for {slug}: {exc}") from exc
            if isinstance(payload, dict):
                raw_jobs = payload.get("data") or payload.get("postings") or []
            else:
                raw_jobs = payload
            if not isinstance(raw_jobs, list):
                raw_jobs = []

            for item in raw_jobs:
                if not isinstance(item, dict):
                    continue
                job_id = item.get("id")
                if job_id is None:
                    continue
                external_id = str(job_id)
                title = str(item.get("text") or item.get("title") or "").strip()
                if not title:
                    continue
                categories = item.get("categories")
                if not isinstance(categories, dict):
                    categories = {}
                location = str(categories.get("location") or "").strip()
                if not location:
                    all_locs = categories.get("allLocations")
                    if isinstance(all_locs, list) and all_locs:
                        location = ", ".join(str(x) for x in all_locs if x)
                hosted_url = (
                    item.get("hostedUrl")
                    or item.get("applyUrl")
                    or f"https://jobs.lever.co/{slug}/{external_id}"
                )
                apply_url = item.get("applyUrl") or hosted_url
                description_html = item.get("description") or ""
                plain = item.get("descriptionPlain") or ""
                list_blocks: list[str] = []
                html_blocks: list[str] = []
                for block in item.get("lists") or []:
                    if not isinstance(block, dict):
                        continue
                    heading = str(block.get("text") or "").strip()
                    content = str(block.get("content") or "")
                    if heading:
                        list_blocks.append(heading)
                        html_blocks.append(f"<h4>{heading}</h4>")
                    if content:
                        html_blocks.append(content)
                        list_blocks.append(strip_html(content))
                additional_html = item.get("additional") or ""
                if additional_html:
                    html_blocks.append(str(additional_html))
                additional_plain = item.get("additionalPlain") or strip_html(additional_html)
                full_html = "\n".join(
                    str(x) for x in [description_html, *html_blocks] if x
                )
                if plain:
                    full_text = "\n".join(
                        str(x)
                        for x in [plain, *list_blocks, additional_plain]
                        if x
                    )
                    full_text = strip_html(full_text)
                else:
                    full_text = strip_html(full_html)

                workplace = str(item.get("workplaceType") or "").lower()
                remote_mode = detect_remote_mode(location, title, workplace)
                if workplace == "remote":
                    from jobsearch.models import RemoteMode

                    remote_mode = RemoteMode.REMOTE
                elif workplace == "hybrid":
                    from jobsearch.models import RemoteMode

                    remote_mode = RemoteMode.HYBRID

                salary_range = item.get("salaryRange")
                salary_min = salary_max = None
                salary_currency = salary_period = None
                if isinstance(salary_range, dict):
                    salary_min = safe_float(salary_range.get("min"))
                    salary_max = safe_float(salary_range.get("max"))
                    salary_currency = salary_range.get("currency")
                    salary_period = salary_range.get("interval")

                commitment = categories.get("commitment")
                jobs.append(
                    RawJob(
                        source_id=self.source_id,
                        source_kind=self.kind,
                        external_id=external_id,
                        url=str(hosted_url),
                        apply_url=str(apply_url),
                        title=title,
                        company=company,
                        location=location,
                        remote_mode=remote_mode,
                        employment_type=str(commitment) if commitment else None,
                        posted_at=to_iso(item.get("createdAt") or item.get("created_at")),
                        description_html=full_html or None,
                        description_text=full_text,
                        ats_vendor="lever",
                        ats_slug=slug.lower(),
                        ats_job_id=external_id,
                        is_direct_employer=True,
                        salary_min=salary_min,
                        salary_max=salary_max,
                        salary_currency=str(salary_currency) if salary_currency else None,
                        salary_period=str(salary_period) if salary_period else None,
                        raw_payload=item,
                    )
                )
        return jobs


LeverAdapter = LeverSource
