"""Workday CXS public job listing/detail API ingestion."""

from __future__ import annotations

import logging
import re
from typing import Any

from jobsearch.ingest.base import (
    BaseSource,
    SourceError,
    detect_remote_mode,
    strip_html,
    to_iso,
)
from jobsearch.models import RawJob

logger = logging.getLogger(__name__)


def _external_path_req_id(external_path: str, bullet_fields: Any = None) -> str | None:
    if isinstance(bullet_fields, list):
        for val in bullet_fields:
            if val and re.search(r"\d", str(val)):
                return str(val).strip()
    segs = [s for s in str(external_path or "").split("/") if s]
    if segs:
        last = segs[-1]
        if "_" in last:
            suffix = last.rsplit("_", 1)[-1].strip()
            if suffix:
                return suffix
        if re.fullmatch(r"[A-Za-z0-9-]*\d[A-Za-z0-9-]*", last):
            return last
    return None


class WorkdaySource(BaseSource):
    kind = "workday"

    def _boards(self) -> list[dict[str, Any]]:
        boards = self.config.get("boards")
        if isinstance(boards, list) and boards:
            merged = {k: v for k, v in self.config.items() if k != "boards"}
            out = []
            for board in boards:
                if isinstance(board, dict) and board.get("tenant") and board.get("site"):
                    b = dict(merged)
                    b.update(board)
                    out.append(b)
            return out
        if self.config.get("tenant") and self.config.get("site"):
            return [self.config]
        return []

    def fetch(self) -> list[RawJob]:
        jobs: list[RawJob] = []
        for board in self._boards():
            tenant = str(board.get("tenant") or "").strip()
            shard = str(board.get("shard") or "wd1").strip()
            site = str(board.get("site") or "").strip()
            if not tenant or not site:
                continue
            company = str(board.get("company") or tenant)
            host = f"https://{tenant}.{shard}.myworkdayjobs.com"
            cxs_base = f"{host}/wday/cxs/{tenant}/{site}"
            list_url = f"{cxs_base}/jobs"
            page_size = int(board.get("page_size") or board.get("limit") or 20)
            max_pages = int(board.get("max_pages") or 5)
            fetch_details = bool(board.get("fetch_details", True))
            locale = str(board.get("locale") or "en-US")

            offset = 0
            total: int | None = None
            for _page in range(max_pages):
                body = {
                    "appliedFacets": {},
                    "limit": page_size,
                    "offset": offset,
                    "searchText": str(board.get("search_text") or ""),
                }
                response = self.fetcher.post(
                    list_url,
                    json=body,
                    headers={"Accept": "application/json", "Content-Type": "application/json"},
                )
                try:
                    payload = response.json()
                except Exception as exc:
                    raise SourceError(f"Workday invalid JSON for {tenant}: {exc}") from exc
                postings = payload.get("jobPostings") if isinstance(payload, dict) else None
                if not isinstance(postings, list):
                    postings = []
                if total is None:
                    try:
                        total = int(payload.get("total", len(postings)))
                    except (TypeError, ValueError):
                        total = len(postings)

                for posting in postings:
                    if not isinstance(posting, dict):
                        continue
                    title = str(posting.get("title") or "").strip()
                    external_path = str(posting.get("externalPath") or "").strip()
                    if not external_path and posting.get("externalUrl"):
                        external_path = str(posting.get("externalUrl"))
                    if not title and not external_path:
                        continue
                    req_id = posting.get("jobReqId")
                    bullet_fields = posting.get("bulletFields")
                    if not req_id and isinstance(bullet_fields, list):
                        for val in bullet_fields:
                            if val and re.search(r"[A-Za-z]*\d", str(val)):
                                req_id = str(val).strip()
                                break
                    if not req_id:
                        req_id = _external_path_req_id(
                            external_path, posting.get("bulletFields")
                        )
                    if not req_id:
                        segs = [s for s in external_path.split("/") if s]
                        req_id = segs[-1] if segs else None
                    external_id = str(req_id or posting.get("id") or external_path)
                    if not external_id:
                        continue
                    if not external_path.startswith("/") and external_path:
                        external_path = "/" + external_path
                    job_url = (
                        f"{host}/{locale}/{site}{external_path}"
                        if external_path
                        else f"{host}/{locale}/{site}"
                    )
                    job_url = job_url.replace("//job", "/job")

                    description_html = ""
                    location = str(posting.get("locationsText") or "").strip()
                    posted_raw = posting.get("postedOn")
                    deadline_raw = None
                    employment_type = None
                    detail_info: dict[str, Any] | None = None

                    if fetch_details and external_path:
                        try:
                            detail_resp = self.fetcher.get(
                                f"{cxs_base}{external_path}",
                                headers={"Accept": "application/json"},
                            )
                            detail_payload = detail_resp.json()
                            if isinstance(detail_payload, dict):
                                info = detail_payload.get("jobPostingInfo")
                                if isinstance(info, dict):
                                    detail_info = info
                                    if info.get("jobDescription"):
                                        description_html = str(info["jobDescription"])
                                    if info.get("title"):
                                        title = str(info["title"]).strip()
                                    if info.get("location"):
                                        location = str(info["location"]).strip()
                                    if info.get("postedOn"):
                                        posted_raw = info["postedOn"]
                                    if info.get("startDate"):
                                        posted_raw = info["startDate"]
                                    deadline_raw = info.get("endDate")
                                    employment_type = info.get("timeType")
                                    if info.get("jobReqId"):
                                        external_id = str(info["jobReqId"])
                                        req_id = external_id
                                    if info.get("externalUrl"):
                                        job_url = str(info["externalUrl"])
                        except Exception as exc:  # detail fetch is best-effort
                            logger.debug(
                                "Workday detail fetch failed for %s: %s", job_url, exc
                            )

                    if not title:
                        title = str(req_id or "Untitled")
                    description_text = strip_html(description_html)
                    remote_mode = detect_remote_mode(
                        location,
                        title,
                        (detail_info or {}).get("remoteType"),
                    )

                    jobs.append(
                        RawJob(
                            source_id=self.source_id,
                            source_kind=self.kind,
                            external_id=external_id,
                            url=job_url,
                            apply_url=job_url,
                            title=title,
                            company=company,
                            location=location,
                            remote_mode=remote_mode,
                            employment_type=str(employment_type)
                            if employment_type
                            else None,
                            posted_at=to_iso(posted_raw),
                            deadline_at=to_iso(deadline_raw),
                            description_html=description_html or None,
                            description_text=description_text,
                            ats_vendor="workday",
                            ats_slug=f"{tenant}:{shard}:{site}".lower(),
                            ats_job_id=str(req_id or external_id),
                            is_direct_employer=True,
                            raw_payload={
                                "listing": posting,
                                "detail": detail_info or {},
                            },
                        )
                    )

                offset += len(postings)
                if not postings or len(postings) < page_size:
                    break
                if total is not None and offset >= total:
                    break
        return jobs


WorkdayAdapter = WorkdaySource
