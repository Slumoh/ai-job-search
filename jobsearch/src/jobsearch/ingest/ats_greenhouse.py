"""Greenhouse public job board API ingestion (US + EU)."""

from __future__ import annotations

import logging
from typing import Any

from jobsearch.ingest.base import BaseSource, SourceError, detect_remote_mode, strip_html, to_iso
from jobsearch.models import RawJob, RemoteMode

logger = logging.getLogger(__name__)


class GreenhouseSource(BaseSource):
    kind = "greenhouse"

    def _boards(self) -> list[dict[str, Any]]:
        boards = self.config.get("boards")
        if isinstance(boards, list) and boards:
            merged = {
                k: v
                for k, v in self.config.items()
                if k not in ("boards",)
            }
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
                    "https://boards-api.eu.greenhouse.io"
                    if region in ("eu", "europe")
                    else "https://boards-api.greenhouse.io"
                )
            url = f"{api_base.rstrip('/')}/v1/boards/{slug}/jobs?content=true"
            response = self.fetcher.get(
                url,
                headers={"Accept": "application/json"},
            )
            try:
                payload = response.json()
            except Exception as exc:
                raise SourceError(f"Greenhouse invalid JSON for {slug}: {exc}") from exc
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
                location_obj = item.get("location")
                if isinstance(location_obj, dict):
                    location = str(location_obj.get("name") or "").strip()
                else:
                    location = str(location_obj or "").strip()
                absolute_url = str(item.get("absolute_url") or "").strip()
                if not absolute_url:
                    host = (
                        "boards.eu.greenhouse.io"
                        if region in ("eu", "europe")
                        else "boards.greenhouse.io"
                    )
                    absolute_url = f"https://{host}/{slug}/jobs/{external_id}"
                content = item.get("content")
                if content is None:
                    content = item.get("description")
                html = str(content) if content else ""
                description_text = strip_html(html)
                posted = (
                    item.get("first_published")
                    or item.get("updated_at")
                    or item.get("published_at")
                )
                remote_mode = detect_remote_mode(location, title)
                if remote_mode == RemoteMode.UNKNOWN and item.get("remote") is True:
                    remote_mode = RemoteMode.REMOTE

                jobs.append(
                    RawJob(
                        source_id=self.source_id,
                        source_kind=self.kind,
                        external_id=external_id,
                        url=absolute_url,
                        apply_url=str(item.get("application_url") or absolute_url),
                        title=title,
                        company=company,
                        location=location,
                        remote_mode=remote_mode,
                        employment_type=item.get("employment_type"),
                        posted_at=to_iso(posted),
                        description_html=html or None,
                        description_text=description_text,
                        skills=list(item.get("skills") or []) if isinstance(item.get("skills"), list) else [],
                        ats_vendor="greenhouse",
                        ats_slug=slug.lower(),
                        ats_job_id=external_id,
                        is_direct_employer=True,
                        raw_payload=item,
                    )
                )
        return jobs


GreenhouseAdapter = GreenhouseSource
