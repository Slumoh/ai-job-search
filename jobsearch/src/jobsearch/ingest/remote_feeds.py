"""Public remote job feed ingestion (Himalayas, WWR, RemoteOK, Arbeitnow, ...)."""

from __future__ import annotations

import hashlib
import logging
from typing import Any

from jobsearch.canonical import extract_ats_identity
from jobsearch.ingest.base import (
    BaseSource,
    SourceError,
    detect_remote_mode,
    parse_feed_xml,
    safe_float,
    strip_html,
    to_iso,
)
from jobsearch.models import RawJob, RemoteMode

logger = logging.getLogger(__name__)


def _ats_fields(url: str, apply_url: str | None = None) -> tuple[str | None, str | None, str | None]:
    vendor, slug, job_id = extract_ats_identity(apply_url or url)
    if not vendor:
        vendor, slug, job_id = extract_ats_identity(url)
    return vendor, slug, job_id


def _clean_id(value: Any, fallback: str) -> str:
    if value is None or str(value).strip() == "":
        return hashlib.sha256(fallback.encode("utf-8")).hexdigest()[:20]
    return str(value).strip()


class HimalayasSource(BaseSource):
    kind = "himalayas"

    def fetch(self) -> list[RawJob]:
        url = str(self.config.get("url") or "https://himalayas.app/jobs/api")
        limit = int(self.config.get("limit") or 50)
        response = self.fetcher.get(
            url,
            params={"limit": str(limit)},
            headers={"Accept": "application/json"},
        )
        try:
            payload = response.json()
        except Exception as exc:
            raise SourceError(f"Himalayas invalid JSON: {exc}") from exc
        if isinstance(payload, list):
            raw_jobs = payload
        elif isinstance(payload, dict):
            raw_jobs = payload.get("jobs") or payload.get("data") or []
        else:
            raw_jobs = []
        jobs: list[RawJob] = []
        for item in raw_jobs:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or item.get("position") or "").strip()
            if not title:
                continue
            guid = item.get("guid") or item.get("id") or item.get("slug")
            company = str(
                item.get("companyName")
                or item.get("company_name")
                or item.get("company")
                or "Unknown"
            ).strip()
            location = item.get("location")
            if not location:
                restrictions = item.get("locationRestrictions")
                if isinstance(restrictions, list):
                    location = ", ".join(str(x) for x in restrictions if x)
                else:
                    location = restrictions
            location = str(location or "").strip()
            if not location and item.get("locations") and isinstance(item["locations"], list):
                location = ", ".join(str(x) for x in item["locations"] if x)
            job_url = str(
                item.get("url")
                or item.get("jobUrl")
                or item.get("applicationLink")
                or (guid if isinstance(guid, str) and guid.startswith("http") else "")
                or (f"https://himalayas.app/jobs/{guid}" if guid else "")
            ).strip()
            if not job_url:
                continue
            apply_url = str(
                item.get("applicationLink")
                or item.get("apply_url")
                or item.get("applyUrl")
                or job_url
            )
            description_html = item.get("description") or item.get("descriptionHtml")
            excerpt = item.get("excerpt") or ""
            if isinstance(description_html, str) and "<" in description_html:
                description_text = strip_html(description_html)
            else:
                description_text = strip_html(
                    str(description_html or excerpt or item.get("descriptionText") or "")
                )
            if not description_html:
                description_html = item.get("descriptionHtml") or excerpt or ""
            if not description_text:
                description_text = strip_html(str(description_html))
            tags = item.get("categories") or item.get("tags") or item.get("skills") or []
            skills: list[str] = []
            if isinstance(tags, list):
                for tag in tags:
                    if isinstance(tag, dict):
                        name = tag.get("name") or tag.get("title")
                        if name:
                            skills.append(str(name))
                    elif tag:
                        skills.append(str(tag))
            posted = (
                item.get("pubDate")
                or item.get("published_at")
                or item.get("publishedAt")
                or item.get("published")
                or item.get("date")
            )
            vendor, ats_slug, ats_job_id = _ats_fields(job_url, apply_url)
            detected_remote = detect_remote_mode(location, title)
            remote_mode = (
                detected_remote if detected_remote != RemoteMode.UNKNOWN else RemoteMode.REMOTE
            )
            jobs.append(
                RawJob(
                    source_id=self.source_id,
                    source_kind=self.kind,
                    external_id=_clean_id(guid, job_url),
                    url=job_url,
                    apply_url=apply_url,
                    title=title,
                    company=company,
                    location=location,
                    remote_mode=remote_mode,
                    employment_type=item.get("employmentType")
                    or item.get("employment_type")
                    or item.get("type"),
                    posted_at=to_iso(posted),
                    description_html=str(description_html) if description_html else None,
                    description_text=description_text,
                    skills=skills,
                    ats_vendor=vendor,
                    ats_slug=ats_slug,
                    ats_job_id=ats_job_id,
                    is_direct_employer=False,
                    salary_min=safe_float(item.get("minSalary") or item.get("salary_min")),
                    salary_max=safe_float(item.get("maxSalary") or item.get("salary_max")),
                    salary_currency=item.get("currency") or item.get("salary_currency"),
                    raw_payload=item,
                )
            )
        return jobs


class WeWorkRemotelySource(BaseSource):
    kind = "weworkremotely"

    def _feeds(self) -> list[str]:
        feeds = self.config.get("feeds")
        if isinstance(feeds, list) and feeds:
            return [str(f) for f in feeds if f]
        if self.config.get("feed_url") or self.config.get("url"):
            return [str(self.config.get("feed_url") or self.config.get("url"))]
        return ["https://weworkremotely.com/remote-jobs.rss"]

    def fetch(self) -> list[RawJob]:
        jobs: list[RawJob] = []
        seen: set[str] = set()
        for feed_url in self._feeds():
            response = self.fetcher.get(
                feed_url,
                headers={"Accept": "application/rss+xml, application/xml, text/xml, */*"},
            )
            items, _ = parse_feed_xml(response.text, base_url=str(response.url))
            for item in items:
                link = str(item.get("link") or "").strip()
                if not link:
                    continue
                guid = str(item.get("guid") or "").strip()
                external_id = guid or link
                if external_id in seen:
                    continue
                seen.add(external_id)
                title = str(item.get("title") or "").strip()
                if not title:
                    continue
                company = str(item.get("company") or "").strip()
                if not company and ":" in title:
                    prefix, rest = title.split(":", 1)
                    if prefix.strip() and rest.strip() and len(prefix.split()) <= 5:
                        company = prefix.strip()
                        title = rest.strip()
                if not company or "@" in company:
                    company = "Unknown"
                location = str(item.get("location") or "").strip()
                description_html = str(item.get("description_html") or "")
                remote_mode = detect_remote_mode(location, title)
                if remote_mode == RemoteMode.UNKNOWN:
                    remote_mode = RemoteMode.REMOTE
                vendor, ats_slug, ats_job_id = _ats_fields(link)
                jobs.append(
                    RawJob(
                        source_id=self.source_id,
                        source_kind=self.kind,
                        external_id=external_id,
                        url=link,
                        apply_url=link,
                        title=title,
                        company=company,
                        location=location,
                        remote_mode=remote_mode,
                        posted_at=to_iso(item.get("published")),
                        description_html=description_html or None,
                        description_text=strip_html(description_html),
                        skills=[str(c) for c in item.get("categories") or []],
                        ats_vendor=vendor,
                        ats_slug=ats_slug,
                        ats_job_id=ats_job_id,
                        is_direct_employer=False,
                        raw_payload=item,
                    )
                )
        return jobs


class RemoteOkSource(BaseSource):
    kind = "remoteok"

    def fetch(self) -> list[RawJob]:
        url = str(self.config.get("url") or "https://remoteok.com/api")
        response = self.fetcher.get(url, headers={"Accept": "application/json"})
        try:
            payload = response.json()
        except Exception as exc:
            raise SourceError(f"RemoteOK invalid JSON: {exc}") from exc
        if isinstance(payload, dict):
            raw_jobs = payload.get("jobs") or payload.get("data") or []
        elif isinstance(payload, list):
            raw_jobs = payload
        else:
            raw_jobs = []
        jobs: list[RawJob] = []
        for item in raw_jobs:
            if not isinstance(item, dict) or item.get("legal"):
                continue
            if not item.get("id") and not item.get("slug") and not item.get("position"):
                continue
            title = str(item.get("position") or item.get("title") or "").strip()
            if not title:
                continue
            job_id = item.get("id") or item.get("slug") or item.get("url")
            company = str(item.get("company") or "Unknown").strip()
            location = str(item.get("location") or "").strip()
            job_url = str(
                item.get("url")
                or (
                    f"https://remoteok.com/remote-jobs/{item.get('slug')}"
                    if item.get("slug")
                    else f"https://remoteok.com/remote-jobs/{job_id}"
                )
            ).strip()
            apply_url = str(item.get("apply_url") or job_url)
            description_html = str(item.get("description") or "")
            tags = item.get("tags")
            skills = [str(t) for t in tags] if isinstance(tags, list) else []
            posted = item.get("epoch") or item.get("date")
            vendor, ats_slug, ats_job_id = _ats_fields(job_url, apply_url)
            jobs.append(
                RawJob(
                    source_id=self.source_id,
                    source_kind=self.kind,
                    external_id=_clean_id(job_id, job_url),
                    url=job_url,
                    apply_url=apply_url,
                    title=title,
                    company=company,
                    location=location,
                    remote_mode=RemoteMode.REMOTE,
                    posted_at=to_iso(posted),
                    description_html=description_html or None,
                    description_text=strip_html(description_html),
                    skills=skills,
                    ats_vendor=vendor,
                    ats_slug=ats_slug,
                    ats_job_id=ats_job_id,
                    salary_min=safe_float(item.get("salary_min")),
                    salary_max=safe_float(item.get("salary_max")),
                    salary_currency=item.get("salary_currency") or "USD",
                    is_direct_employer=False,
                    raw_payload=item,
                )
            )
        return jobs


class ArbeitnowSource(BaseSource):
    kind = "arbeitnow"

    def fetch(self) -> list[RawJob]:
        url = str(self.config.get("url") or "https://www.arbeitnow.com/api/job-board-api")
        response = self.fetcher.get(url, headers={"Accept": "application/json"})
        try:
            payload = response.json()
        except Exception as exc:
            raise SourceError(f"Arbeitnow invalid JSON: {exc}") from exc
        if isinstance(payload, list):
            raw_jobs = payload
        elif isinstance(payload, dict):
            raw_jobs = payload.get("data") or payload.get("jobs") or []
        else:
            raw_jobs = []
        jobs: list[RawJob] = []
        for item in raw_jobs:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            if not title:
                continue
            job_url = str(item.get("url") or "").strip()
            if not job_url:
                slug = item.get("slug")
                if not slug:
                    continue
                job_url = f"https://www.arbeitnow.com/jobs/{slug}"
            company = str(
                item.get("company_name") or item.get("company") or "Unknown"
            ).strip()
            location = str(item.get("location") or "").strip()
            description_html = str(item.get("description") or "")
            remote_mode = (
                RemoteMode.REMOTE
                if item.get("remote") is True
                else detect_remote_mode(location, title)
            )
            job_types = item.get("job_types")
            employment_type = None
            if isinstance(job_types, list) and job_types:
                employment_type = ", ".join(str(x) for x in job_types if x)
            elif isinstance(job_types, str) and job_types:
                employment_type = job_types
            tags = item.get("tags")
            skills = [str(t) for t in tags] if isinstance(tags, list) else []
            vendor, ats_slug, ats_job_id = _ats_fields(job_url)
            jobs.append(
                RawJob(
                    source_id=self.source_id,
                    source_kind=self.kind,
                    external_id=_clean_id(item.get("slug") or item.get("id"), job_url),
                    url=job_url,
                    apply_url=str(item.get("apply_url") or job_url),
                    title=title,
                    company=company,
                    location=location,
                    remote_mode=remote_mode,
                    employment_type=employment_type,
                    posted_at=to_iso(item.get("created_at") or item.get("created")),
                    description_html=description_html or None,
                    description_text=strip_html(description_html),
                    skills=skills,
                    ats_vendor=vendor,
                    ats_slug=ats_slug,
                    ats_job_id=ats_job_id,
                    is_direct_employer=False,
                    raw_payload=item,
                )
            )
        return jobs


class WorkingNomadsSource(BaseSource):
    kind = "working_nomads"

    def fetch(self) -> list[RawJob]:
        url = str(
            self.config.get("url")
            or "https://www.workingnomads.com/api/exposed_jobs/"
        )
        response = self.fetcher.get(url, headers={"Accept": "application/json"})
        try:
            payload = response.json()
        except Exception as exc:
            raise SourceError(f"Working Nomads invalid JSON: {exc}") from exc
        if isinstance(payload, list):
            raw_jobs = payload
        elif isinstance(payload, dict):
            raw_jobs = payload.get("jobs") or payload.get("data") or []
        else:
            raw_jobs = []
        jobs: list[RawJob] = []
        for item in raw_jobs:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            if not title:
                continue
            job_url = str(
                item.get("url")
                or item.get("apply_url")
                or (
                    f"https://www.workingnomads.com/job/{item.get('id')}"
                    if item.get("id")
                    else ""
                )
            ).strip()
            if not job_url:
                continue
            company = str(item.get("company") or "Unknown").strip()
            location = str(item.get("location") or "").strip()
            description_html = str(item.get("description") or "")
            tags = item.get("tags")
            skills: list[str] = []
            if isinstance(tags, list):
                skills = [str(t) for t in tags if t]
            elif isinstance(tags, str):
                skills = [t.strip() for t in tags.split(",") if t.strip()]
            vendor, ats_slug, ats_job_id = _ats_fields(job_url)
            posted = (
                item.get("pub_date")
                or item.get("published")
                or item.get("published_at")
                or item.get("created_at")
            )
            jobs.append(
                RawJob(
                    source_id=self.source_id,
                    source_kind=self.kind,
                    external_id=_clean_id(item.get("id"), job_url),
                    url=job_url,
                    apply_url=str(item.get("apply_url") or job_url),
                    title=title,
                    company=company,
                    location=location,
                    remote_mode=RemoteMode.REMOTE,
                    posted_at=to_iso(posted),
                    description_html=description_html or None,
                    description_text=strip_html(description_html),
                    skills=skills,
                    ats_vendor=vendor,
                    ats_slug=ats_slug,
                    ats_job_id=ats_job_id,
                    is_direct_employer=False,
                    raw_payload=item,
                )
            )
        return jobs


class NoDeskSource(BaseSource):
    kind = "nodesk"

    def fetch(self) -> list[RawJob]:
        url = str(
            self.config.get("url") or "https://nodesk.co/remote-jobs/index.xml"
        )
        response = self.fetcher.get(
            url,
            headers={"Accept": "application/rss+xml, application/xml, text/xml, */*"},
        )
        items, _ = parse_feed_xml(response.text, base_url=str(response.url))
        jobs: list[RawJob] = []
        for item in items:
            link = str(item.get("link") or "").strip()
            if not link:
                continue
            title = str(item.get("title") or "").strip()
            if not title:
                continue
            company = str(item.get("company") or "").strip()
            if not company or "@" in company:
                company = "Unknown"
            location = str(item.get("location") or "").strip()
            description_html = str(item.get("description_html") or "")
            vendor, ats_slug, ats_job_id = _ats_fields(link)
            jobs.append(
                RawJob(
                    source_id=self.source_id,
                    source_kind=self.kind,
                    external_id=_clean_id(item.get("guid"), link),
                    url=link,
                    apply_url=link,
                    title=title,
                    company=company,
                    location=location,
                    remote_mode=RemoteMode.REMOTE,
                    posted_at=to_iso(item.get("published")),
                    description_html=description_html or None,
                    description_text=strip_html(description_html),
                    skills=[str(c) for c in item.get("categories") or []],
                    ats_vendor=vendor,
                    ats_slug=ats_slug,
                    ats_job_id=ats_job_id,
                    is_direct_employer=False,
                    raw_payload=item,
                )
            )
        return jobs


# Convenient aliases
RemoteOKSource = RemoteOkSource
HimalayasAdapter = HimalayasSource
WeWorkRemotelyAdapter = WeWorkRemotelySource
RemoteOKAdapter = RemoteOkSource
ArbeitnowAdapter = ArbeitnowSource
WorkingNomadsAdapter = WorkingNomadsSource
NoDeskAdapter = NoDeskSource
