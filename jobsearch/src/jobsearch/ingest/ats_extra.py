"""Extra ATS adapters: Teamtailor RSS, Recruitee XML, BambooHR, Breezy, Workable."""

from __future__ import annotations

import hashlib
import logging
import xml.etree.ElementTree as ET
from typing import Any
from urllib.parse import urljoin

from jobsearch.canonical import canonicalize_url, extract_ats_identity
from jobsearch.ingest.base import (
    BaseSource,
    SourceError,
    detect_remote_mode,
    local_name,
    parse_feed_xml,
    safe_float,
    strip_html,
    to_iso,
)
from jobsearch.models import RawJob, RemoteMode

logger = logging.getLogger(__name__)


def _board_configs(config: dict[str, Any], id_key: str = "slug") -> list[dict[str, Any]]:
    boards = config.get("boards")
    if isinstance(boards, list) and boards:
        merged = {k: v for k, v in config.items() if k != "boards"}
        out = []
        for board in boards:
            if isinstance(board, str):
                board = {id_key: board}
            if isinstance(board, dict) and board.get(id_key):
                b = dict(merged)
                b.update(board)
                out.append(b)
        return out
    if config.get(id_key):
        return [config]
    return []


def _start_url(board: dict[str, Any], kind: str) -> str:
    for key in ("feed_url", "url", "api_url"):
        if board.get(key):
            return str(board[key])
    slug = str(board.get("slug") or board.get("company") or "").strip()
    if not slug:
        return ""
    if slug.startswith(("http://", "https://")):
        return slug
    if kind == "workable":
        return f"https://apply.workable.com/api/v1/widget/accounts/{slug}?details=true"
    domains = {
        "teamtailor": "teamtailor.com",
        "recruitee": "recruitee.com",
        "bamboohr": "bamboohr.com",
        "breezy": "breezy.hr",
    }
    host = slug if "." in slug else f"{slug}.{domains.get(kind, kind)}"
    if kind == "teamtailor":
        return f"https://{host}/jobs.rss"
    if kind == "recruitee":
        return f"https://{host}/api/feeds/offers.xml"
    if kind == "bamboohr":
        return f"https://{host}/careers/list"
    if kind == "breezy":
        return f"https://{host}/json"
    return ""


class TeamtailorSource(BaseSource):
    """Teamtailor RSS feed with pagination repeat/loop guard."""

    kind = "teamtailor"

    def fetch(self) -> list[RawJob]:
        jobs: list[RawJob] = []
        for board in _board_configs(self.config):
            slug = str(board.get("slug") or "").strip().lower()
            start_url = _start_url(board, "teamtailor")
            if not start_url:
                continue
            if not slug:
                slug = start_url.split("//", 1)[-1].split(".", 1)[0].lower()
            company = str(board.get("company") or self.config.get("company") or slug)
            max_pages = int(board.get("max_pages") or self.config.get("max_pages") or 10)
            current_url = start_url
            visited_pages: set[str] = set()
            content_hashes: set[str] = set()
            seen_items: set[str] = set()
            page_count = 0

            for _page in range(max_pages):
                canon_page = canonicalize_url(current_url)
                if not canon_page or canon_page in visited_pages:
                    break
                visited_pages.add(canon_page)
                page_count += 1
                response = self.fetcher.get(
                    current_url,
                    headers={
                        "Accept": "application/rss+xml, application/xml, text/xml, */*"
                    },
                )
                body = response.text
                body_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
                if body_hash in content_hashes:
                    # Repeated content (same page served again) -> stop.
                    break
                content_hashes.add(body_hash)
                items, next_url = parse_feed_xml(body, base_url=str(response.url))
                for item in items:
                    link = str(item.get("link") or "").strip()
                    guid = str(item.get("guid") or "").strip()
                    external_id = guid or link
                    if not external_id:
                        continue
                    if external_id in seen_items:
                        continue
                    seen_items.add(external_id)
                    title = str(item.get("title") or "").strip()
                    if not title:
                        continue
                    if not link:
                        continue
                    computed_link = urljoin(str(response.url), link)
                    _, _, extracted_id = extract_ats_identity(computed_link)
                    job_id = extracted_id or external_id
                    item_company = str(item.get("company") or "").strip()
                    if not item_company or "@" in item_company:
                        item_company = company
                    description_html = str(item.get("description_html") or "")
                    location = str(item.get("location") or "").strip()
                    remote_mode = detect_remote_mode(location, title)
                    jobs.append(
                        RawJob(
                            source_id=self.source_id,
                            source_kind=self.kind,
                            external_id=external_id,
                            url=computed_link,
                            apply_url=computed_link,
                            title=title,
                            company=item_company,
                            location=location,
                            remote_mode=remote_mode,
                            posted_at=to_iso(item.get("published")),
                            description_html=description_html or None,
                            description_text=strip_html(description_html),
                            skills=[str(c) for c in item.get("categories") or []],
                            ats_vendor="teamtailor",
                            ats_slug=slug,
                            ats_job_id=str(job_id) if job_id else None,
                            is_direct_employer=True,
                            raw_payload=item,
                        )
                    )

                if not next_url:
                    break
                next_canon = canonicalize_url(next_url)
                if not next_canon or next_canon == canon_page or next_canon in visited_pages:
                    break
                current_url = next_url

            self.next_cursor = {
                "pages_fetched": page_count,
                "last_url": canonicalize_url(current_url),
            }
        return jobs


def _xml_value(mapping: dict[str, str], *names: str) -> str:
    for name in names:
        val = mapping.get(name)
        if val:
            return val.strip()
    return ""


class RecruiteeSource(BaseSource):
    """Recruitee XML offers feed (/api/feeds/offers.xml)."""

    kind = "recruitee_xml"

    def fetch(self) -> list[RawJob]:
        jobs: list[RawJob] = []
        for board in _board_configs(self.config):
            slug = str(board.get("slug") or "").strip().lower()
            url = _start_url(board, "recruitee")
            if not url:
                continue
            if not slug:
                host = url.split("//", 1)[-1].split("/", 1)[0]
                slug = host.split(".")[0].lower()
            company = str(board.get("company") or self.config.get("company") or slug)
            response = self.fetcher.get(
                url,
                headers={"Accept": "application/xml, text/xml, */*"},
            )
            body = response.text
            try:
                root = ET.fromstring(body.encode("utf-8"))
            except ET.ParseError as exc:
                raise SourceError(f"Recruitee invalid XML for {slug}: {exc}") from exc

            offer_elems = [
                elem for elem in root.iter() if local_name(elem.tag).lower() == "offer"
            ]
            if not offer_elems:
                # Some feeds use <job> instead of <offer>.
                offer_elems = [
                    elem for elem in root.iter() if local_name(elem.tag).lower() == "job"
                ]

            for elem in offer_elems:
                values: dict[str, str] = {}
                for child in list(elem):
                    name = local_name(child.tag).lower()
                    text = "".join(child.itertext()).strip()
                    if name and text and name not in values:
                        values[name] = text
                offer_id = _xml_value(values, "id", "guid", "identifier")
                title = _xml_value(values, "title", "name")
                if not title:
                    continue
                career_url = _xml_value(
                    values, "careers_url", "career_url", "url", "link", "public_url"
                )
                apply_url = _xml_value(
                    values, "apply_url", "application_url", "careers_url", "url"
                )
                if not career_url:
                    career_url = f"https://{slug}.recruitee.com/o/{offer_id}"
                if not apply_url:
                    apply_url = career_url
                if not offer_id:
                    offer_id = extract_ats_identity(career_url)[2] or career_url
                location_parts = [
                    _xml_value(values, "location", "city"),
                    _xml_value(values, "state", "region"),
                    _xml_value(values, "country"),
                ]
                location = ", ".join(dict.fromkeys(p for p in location_parts if p))
                description_html = _xml_value(values, "description", "description_html")
                remote_raw = _xml_value(values, "remote", "remote_work", "is_remote").lower()
                if remote_raw in ("true", "1", "yes"):
                    remote_mode = RemoteMode.REMOTE
                else:
                    remote_mode = detect_remote_mode(location, title)
                posted = _xml_value(
                    values, "published_at", "created_at", "published", "date"
                )
                salary_min = safe_float(_xml_value(values, "salary_min", "min_salary"))
                salary_max = safe_float(_xml_value(values, "salary_max", "max_salary"))
                currency = _xml_value(values, "salary_currency", "currency") or None
                employment_type = (
                    _xml_value(values, "employment_type", "contract_type", "type")
                    or None
                )
                skills: list[str] = []
                tags_val = _xml_value(values, "tags", "skills")
                if tags_val:
                    skills = [t.strip() for t in tags_val.split(",") if t.strip()]
                jobs.append(
                    RawJob(
                        source_id=self.source_id,
                        source_kind=self.kind,
                        external_id=str(offer_id),
                        url=career_url,
                        apply_url=apply_url,
                        title=title,
                        company=company,
                        location=location,
                        remote_mode=remote_mode,
                        employment_type=employment_type,
                        posted_at=to_iso(posted),
                        description_html=description_html or None,
                        description_text=strip_html(description_html),
                        skills=skills,
                        ats_vendor="recruitee",
                        ats_slug=slug,
                        ats_job_id=str(offer_id),
                        salary_min=salary_min,
                        salary_max=salary_max,
                        salary_currency=currency,
                        is_direct_employer=True,
                        raw_payload=values,
                    )
                )
        return jobs


class BambooHRSource(BaseSource):
    kind = "bamboohr"

    def fetch(self) -> list[RawJob]:
        jobs: list[RawJob] = []
        for board in _board_configs(self.config):
            if not board.get("slug") and board.get("company"):
                board = dict(board)
                board.setdefault("slug", board["company"])
            if not board.get("company") and board.get("slug"):
                board = dict(board)
                board["company"] = board["slug"]
            slug = str(board.get("slug") or board.get("company") or "").strip().lower()
            url = _start_url(board, "bamboohr")
            if not url or not slug:
                continue
            company = str(board.get("company_name") or board.get("company") or slug)
            explicit_url = any(board.get(k) for k in ("url", "feed_url", "api_url"))
            candidates = (
                [url]
                if explicit_url
                else [
                    url,
                    f"https://api.bamboohr.com/api/gateway.php/{slug}/v1/careers/jobs",
                ]
            )
            payload: Any = None
            last_exc: Exception | None = None
            for candidate_url in candidates:
                try:
                    response = self.fetcher.get(
                        candidate_url, headers={"Accept": "application/json"}
                    )
                    payload = response.json()
                    break
                except Exception as exc:
                    last_exc = exc
                    logger.debug(
                        "BambooHR endpoint %s failed for %s: %s",
                        candidate_url,
                        slug,
                        exc,
                    )
            if payload is None:
                raise SourceError(f"BambooHR fetch failed for {slug}: {last_exc}")
            if isinstance(payload, list):
                raw_jobs = payload
            elif isinstance(payload, dict):
                raw_jobs = (
                    payload.get("result")
                    or payload.get("jobs")
                    or payload.get("data")
                    or []
                )
            else:
                raw_jobs = []
            for item in raw_jobs:
                if not isinstance(item, dict):
                    continue
                job_id = (
                    item.get("id")
                    or item.get("jobOpeningId")
                    or item.get("jobId")
                    or item.get("jobOpeningId")
                )
                title = str(
                    item.get("jobOpeningName")
                    or item.get("title")
                    or item.get("name")
                    or ""
                ).strip()
                if not title:
                    continue
                if job_id is None:
                    job_id = hashlib.sha256(title.encode()).hexdigest()[:12]
                location = item.get("location")
                if isinstance(location, dict):
                    location = location.get("name") or location.get("city") or ""
                if not location and isinstance(item.get("locationName"), str):
                    location = item["locationName"]
                location = str(location or "").strip()
                job_url = (
                    item.get("url")
                    or item.get("jobUrl")
                    or f"https://{slug}.bamboohr.com/careers/{job_id}"
                )
                description_html = str(
                    item.get("description") or item.get("descriptionHtml") or ""
                )
                remote_mode = detect_remote_mode(location, title)
                if item.get("isRemote") is True:
                    remote_mode = RemoteMode.REMOTE
                posted = (
                    item.get("postedDate")
                    or item.get("datePosted")
                    or item.get("publishedDate")
                    or item.get("date")
                )
                jobs.append(
                    RawJob(
                        source_id=self.source_id,
                        source_kind=self.kind,
                        external_id=str(job_id),
                        url=str(job_url),
                        apply_url=str(item.get("applyUrl") or job_url),
                        title=title,
                        company=company,
                        location=location,
                        remote_mode=remote_mode,
                        employment_type=item.get("employmentStatusLabel")
                        or item.get("employmentType")
                        or item.get("type"),
                        posted_at=to_iso(posted),
                        description_html=description_html or None,
                        description_text=strip_html(description_html),
                        ats_vendor="bamboohr",
                        ats_slug=slug,
                        ats_job_id=str(job_id),
                        is_direct_employer=True,
                        raw_payload=item,
                    )
                )
        return jobs


class BreezySource(BaseSource):
    kind = "breezy"

    def fetch(self) -> list[RawJob]:
        jobs: list[RawJob] = []
        for board in _board_configs(self.config):
            slug = str(board.get("slug") or "").strip().lower()
            url = _start_url(board, "breezy")
            if not url:
                continue
            if not slug:
                slug = url.split("//", 1)[-1].split(".", 1)[0].lower()
            company = str(board.get("company") or self.config.get("company") or slug)
            response = self.fetcher.get(url, headers={"Accept": "application/json"})
            try:
                payload = response.json()
            except Exception as exc:
                raise SourceError(f"Breezy invalid JSON for {slug}: {exc}") from exc
            if isinstance(payload, list):
                raw_jobs = payload
            elif isinstance(payload, dict):
                raw_jobs = (
                    payload.get("positions")
                    or payload.get("jobs")
                    or payload.get("data")
                    or []
                )
            else:
                raw_jobs = []
            for item in raw_jobs:
                if not isinstance(item, dict):
                    continue
                job_id = item.get("id") or item.get("_id")
                title = str(item.get("name") or item.get("title") or "").strip()
                if job_id is None or not title:
                    continue
                location = item.get("location")
                if isinstance(location, dict):
                    location = (
                        location.get("name")
                        or location.get("city")
                        or location.get("location")
                        or ""
                    )
                location = str(location or "").strip()
                job_url = (
                    item.get("url")
                    or item.get("apply_url")
                    or f"https://{slug}.breezy.hr/p/{job_id}"
                )
                description_html = str(
                    item.get("description") or item.get("description_html") or ""
                )
                remote_raw = item.get("is_remote", item.get("remote"))
                remote_mode = detect_remote_mode(location, title)
                if remote_raw is True:
                    remote_mode = RemoteMode.REMOTE
                posted = (
                    item.get("published_date")
                    or item.get("publishedDate")
                    or item.get("created_date")
                    or item.get("date")
                )
                jobs.append(
                    RawJob(
                        source_id=self.source_id,
                        source_kind=self.kind,
                        external_id=str(job_id),
                        url=str(job_url),
                        apply_url=str(item.get("apply_url") or job_url),
                        title=title,
                        company=company,
                        location=location,
                        remote_mode=remote_mode,
                        employment_type=item.get("type") or item.get("employment_type"),
                        posted_at=to_iso(posted),
                        description_html=description_html or None,
                        description_text=strip_html(description_html),
                        ats_vendor="breezy",
                        ats_slug=slug,
                        ats_job_id=str(job_id),
                        is_direct_employer=True,
                        raw_payload=item,
                    )
                )
        return jobs


class WorkableSource(BaseSource):
    """Workable public widget API with gentle conditional-request caching."""

    kind = "workable"

    def fetch(self) -> list[RawJob]:
        jobs: list[RawJob] = []
        for board in _board_configs(self.config):
            slug = str(board.get("slug") or "").strip().lower()
            url = _start_url(board, "workable")
            if not url:
                continue
            if not slug:
                slug = str(board.get("company") or "").strip().lower()
            if not slug:
                continue
            company = str(board.get("company") or self.config.get("company") or slug)

            headers = {"Accept": "application/json"}
            source_row = None
            if self.store is not None:
                try:
                    source_row = self.store.get_source(self.source_id)
                except Exception:
                    source_row = None
            if source_row:
                if source_row.get("etag"):
                    headers["If-None-Match"] = str(source_row["etag"])
                if source_row.get("last_modified"):
                    headers["If-Modified-Since"] = str(source_row["last_modified"])

            response = self.fetcher.get(url, headers=headers)
            if response.status_code == 304:
                continue
            self.next_etag = response.headers.get("ETag") or response.headers.get("etag")
            self.next_last_modified = response.headers.get("Last-Modified") or response.headers.get(
                "last-modified"
            )
            try:
                payload = response.json()
            except Exception as exc:
                raise SourceError(f"Workable invalid JSON for {slug}: {exc}") from exc
            if isinstance(payload, list):
                raw_jobs = payload
            elif isinstance(payload, dict):
                raw_jobs = payload.get("jobs") or payload.get("data") or payload.get("results") or []
            else:
                raw_jobs = []
            for item in raw_jobs:
                if not isinstance(item, dict):
                    continue
                job_id = item.get("shortcode") or item.get("id")
                title = str(item.get("title") or item.get("name") or "").strip()
                if job_id is None or not title:
                    continue
                location_obj = item.get("location")
                if isinstance(location_obj, dict):
                    location_parts = [
                        str(location_obj.get(k) or "").strip()
                        for k in ("city", "region", "state", "country")
                    ]
                    location = ", ".join(dict.fromkeys(p for p in location_parts if p))
                    if not location:
                        location = str(location_obj.get("name") or "").strip()
                else:
                    location = str(location_obj or "").strip()
                job_url = (
                    item.get("url")
                    or item.get("shortlink")
                    or item.get("application_url")
                    or f"https://apply.workable.com/{slug}/j/{job_id}/"
                )
                description_html = str(
                    item.get("description") or item.get("description_html") or ""
                )
                remote_mode = detect_remote_mode(location, title)
                if item.get("telecommuting") is True or item.get("remote") is True:
                    remote_mode = RemoteMode.REMOTE
                posted = (
                    item.get("published_on")
                    or item.get("published_at")
                    or item.get("created_at")
                    or item.get("createdAt")
                )
                salary_min = safe_float(item.get("salary_min"))
                salary_max = safe_float(item.get("salary_max"))
                if salary_min is None and isinstance(item.get("salary"), dict):
                    salary_min = safe_float(item["salary"].get("min"))
                    salary_max = safe_float(item["salary"].get("max"))
                jobs.append(
                    RawJob(
                        source_id=self.source_id,
                        source_kind=self.kind,
                        external_id=str(job_id),
                        url=str(job_url),
                        apply_url=str(item.get("application_url") or job_url),
                        title=title,
                        company=company,
                        location=location,
                        remote_mode=remote_mode,
                        employment_type=item.get("employment_type") or item.get("type"),
                        posted_at=to_iso(posted),
                        description_html=description_html or None,
                        description_text=strip_html(description_html),
                        ats_vendor="workable",
                        ats_slug=slug,
                        ats_job_id=str(job_id),
                        salary_min=salary_min,
                        salary_max=salary_max,
                        salary_currency=item.get("salary_currency"),
                        is_direct_employer=True,
                        raw_payload=item,
                    )
                )
        return jobs


TeamtailorAdapter = TeamtailorSource
RecruiteeAdapter = RecruiteeSource
RecruiteeXMLSource = RecruiteeSource
BambooHRAdapter = BambooHRSource
BreezyAdapter = BreezySource
WorkableAdapter = WorkableSource
