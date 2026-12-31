"""Getro-powered Australian VC portfolio boards (Next.js public data API).

Getro boards expose a public ``__NEXT_DATA__`` payload on their ``/jobs`` HTML
page containing the current Next.js ``buildId``.  The same data is available as
JSON at ``/_next/data/{buildId}/jobs.json?q=<keyword>`` (and per-job detail JSON
at ``/_next/data/{buildId}/companies/{company}/jobs/{slug}.json``).  The
official Getro API requires authentication, so this public Next.js route is the
zero-token discovery path.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

from bs4 import BeautifulSoup

from jobsearch.canonical import extract_ats_identity
from jobsearch.ingest.base import (
    BaseSource,
    SourceError,
    detect_remote_mode,
    strip_html,
    to_iso,
)
from jobsearch.models import RawJob, RemoteMode

logger = logging.getLogger(__name__)

DEFAULT_KEYWORDS = (
    "data",
    "analyst",
    "finance",
    "economics",
    "research",
    "operations",
    "reporting",
    "commercial",
)

# AU / APAC / remote location signals.  Used against Getro's ``locations`` and
# ``searchableLocations`` arrays so global boards (e.g. Antler) are filtered to
# roles relevant to an Australia-based candidate.
DEFAULT_LOCATION_KEYWORDS = (
    "australia",
    "australian",
    "sydney",
    "melbourne",
    "brisbane",
    "perth",
    "adelaide",
    "canberra",
    "hobart",
    "darwin",
    "new south wales",
    "victoria",
    "queensland",
    "western australia",
    "south australia",
    "tasmania",
    "nsw",
    "vic",
    "qld",
    "wa",
    "sa",
    "tas",
    "new zealand",
    "auckland",
    "wellington",
    "apac",
    "asia pacific",
    "asia-pacific",
    "japan",
    "tokyo",
    "korea",
    "seoul",
    "singapore",
    "malaysia",
    "kuala lumpur",
    "indonesia",
    "jakarta",
    "philippines",
    "manila",
    "thailand",
    "bangkok",
    "vietnam",
    "hanoi",
    "ho chi minh",
    "india",
    "bangalore",
    "bengaluru",
    "mumbai",
    "delhi",
    "gurugram",
    "gurgaon",
    "hyderabad",
    "pune",
    "chennai",
    "china",
    "shanghai",
    "beijing",
    "shenzhen",
    "taiwan",
    "taipei",
    "hong kong",
    "remote",
    "worldwide",
    "anywhere",
    "global",
    "work from home",
    "wfh",
    "distributed",
)


def _matches_keywords(text: str, keywords: tuple[str, ...] | list[str]) -> bool:
    low = (text or "").lower()
    if not low:
        return False
    for kw in keywords:
        term = str(kw).strip().lower()
        if not term:
            continue
        if re.search(r"(?<![a-z0-9])" + re.escape(term) + r"(?![a-z0-9])", low):
            return True
    return False


def _as_location_list(value: Any) -> list[str]:
    out: list[str] = []
    if isinstance(value, str):
        text = value.strip()
        if text:
            out.append(text)
    elif isinstance(value, list):
        for entry in value:
            if isinstance(entry, str):
                text = entry.strip()
                if text:
                    out.append(text)
            elif isinstance(entry, dict):
                for key in ("name", "description", "label", "city", "location"):
                    val = entry.get(key)
                    if isinstance(val, str) and val.strip():
                        out.append(val.strip())
                        break
    elif isinstance(value, dict):
        for key in ("name", "description", "label"):
            val = value.get(key)
            if isinstance(val, str) and val.strip():
                out.append(val.strip())
                break
    return out


def _dedupe_strings(values: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for value in values:
        if value and value not in seen:
            seen.add(value)
            out.append(value)
    return out


def _dig(payload: Any, *path: str) -> Any:
    cur = payload
    for key in path:
        if not isinstance(cur, dict) or key not in cur:
            return None
        cur = cur[key]
    return cur


def _extract_found_jobs(payload: Any) -> list[dict[str, Any]]:
    """Find the ``jobs.found`` list in different Next.js data envelopes."""
    candidates: list[Any] = [
        _dig(payload, "pageProps", "initialState", "jobs", "found"),
        _dig(payload, "props", "pageProps", "initialState", "jobs", "found"),
        _dig(payload, "initialState", "jobs", "found"),
        _dig(payload, "pageProps", "jobs", "found"),
        _dig(payload, "jobs", "found"),
    ]
    for candidate in candidates:
        if isinstance(candidate, list):
            return [item for item in candidate if isinstance(item, dict)]

    # Fallback: breadth-first search for an envelope containing "found".
    queue: list[Any] = [payload]
    seen: set[int] = set()
    while queue:
        cur = queue.pop(0)
        if id(cur) in seen:
            continue
        seen.add(id(cur))
        if isinstance(cur, dict):
            found = cur.get("found")
            if isinstance(found, list):
                return [item for item in found if isinstance(item, dict)]
            queue.extend(v for v in cur.values() if isinstance(v, (dict, list)))
        elif isinstance(cur, list):
            queue.extend(v for v in cur if isinstance(v, (dict, list)))
    return []


def _extract_current_job(payload: Any) -> dict[str, Any]:
    candidates: list[Any] = [
        _dig(payload, "pageProps", "initialState", "jobs", "currentJob"),
        _dig(payload, "props", "pageProps", "initialState", "jobs", "currentJob"),
        _dig(payload, "initialState", "jobs", "currentJob"),
        _dig(payload, "pageProps", "jobs", "currentJob"),
        _dig(payload, "currentJob"),
    ]
    for candidate in candidates:
        if isinstance(candidate, dict):
            return candidate

    queue: list[Any] = [payload]
    seen: set[int] = set()
    while queue:
        cur = queue.pop(0)
        if id(cur) in seen:
            continue
        seen.add(id(cur))
        if isinstance(cur, dict):
            job = cur.get("currentJob")
            if isinstance(job, dict):
                return job
            queue.extend(v for v in cur.values() if isinstance(v, (dict, list)))
        elif isinstance(cur, list):
            queue.extend(v for v in cur if isinstance(v, (dict, list)))
    return {}


def _extract_build_id(html_text: str) -> str | None:
    if not html_text:
        return None
    try:
        soup = BeautifulSoup(html_text, "html.parser")
        script = soup.find("script", id="__NEXT_DATA__")
        if script is not None:
            raw = script.string or script.get_text() or ""
            if raw.strip():
                try:
                    data = json.loads(raw)
                    if isinstance(data, dict) and data.get("buildId"):
                        return str(data["buildId"]).strip()
                except (ValueError, TypeError):
                    pass
    except Exception:
        pass
    match = re.search(r'"buildId"\s*:\s*"([^"]+)"', html_text)
    if match:
        return match.group(1).strip()
    return None


def _work_mode(mode: Any) -> RemoteMode | None:
    low = str(mode or "").strip().lower().replace("-", "_").replace(" ", "_")
    if low in ("remote", "fully_remote", "full_remote", "remote_only"):
        return RemoteMode.REMOTE
    if low in ("hybrid", "flexible"):
        return RemoteMode.HYBRID
    if low in ("on_site", "onsite", "office", "in_office", "in_person"):
        return RemoteMode.ONSITE
    return None


class GetroVcSource(BaseSource):
    """Generic Getro Next.js data connector for Australian VC job boards."""

    kind = "getro_vc"

    def _boards(self) -> list[dict[str, Any]]:
        boards = self.config.get("boards")
        if isinstance(boards, list) and boards:
            merged = {k: v for k, v in self.config.items() if k != "boards"}
            out: list[dict[str, Any]] = []
            for board in boards:
                if isinstance(board, str):
                    board = {"board_url": board, "slug": board}
                if not isinstance(board, dict):
                    continue
                b = dict(merged)
                b.update(board)
                if not (b.get("board_url") or b.get("url")):
                    slug = str(b.get("slug") or "").strip()
                    if slug.startswith(("http://", "https://")):
                        b["board_url"] = slug
                    elif slug:
                        b["board_url"] = f"https://{slug}/jobs"
                if b.get("board_url") or b.get("url"):
                    out.append(b)
            return out
        if self.config.get("board_url") or self.config.get("url"):
            return [self.config]
        return []

    def _keywords(self, board: dict[str, Any]) -> list[str]:
        for key in ("keywords", "target_keywords", "search_keywords"):
            values = board.get(key)
            if isinstance(values, list) and values:
                return [str(v).strip() for v in values if str(v).strip()]
        return list(DEFAULT_KEYWORDS)

    def _location_keywords(self, board: dict[str, Any]) -> list[str]:
        values = board.get("location_keywords")
        if isinstance(values, list) and values:
            return [str(v).strip() for v in values if str(v).strip()]
        return list(DEFAULT_LOCATION_KEYWORDS)

    def _discover_build_id(self, board_url: str) -> str:
        response = self.fetcher.get(
            board_url,
            headers={
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
            },
        )
        build_id = _extract_build_id(response.text)
        if not build_id:
            raise SourceError(f"Getro buildId not found on {board_url}")
        return build_id

    def _fetch_detail(
        self,
        origin: str,
        build_id: str,
        company_slug: str,
        job_slug: str,
    ) -> dict[str, Any]:
        url = (
            f"{origin}/_next/data/{quote(build_id, safe='')}/companies/"
            f"{quote(company_slug, safe='')}/jobs/{quote(job_slug, safe='')}.json"
        )
        response = self.fetcher.get(url, headers={"Accept": "application/json"})
        try:
            payload = response.json()
        except Exception as exc:
            raise SourceError(f"Getro invalid detail JSON for {url}: {exc}") from exc
        return _extract_current_job(payload)

    def _build_job(
        self,
        *,
        board: dict[str, Any],
        board_url: str,
        origin: str,
        listing: dict[str, Any],
        detail: dict[str, Any],
        detail_requested: bool,
        location_keywords: list[str],
    ) -> RawJob | None:
        title = str(detail.get("title") or listing.get("title") or "").strip()
        if not title:
            return None

        org = detail.get("organization")
        if not isinstance(org, dict):
            org = listing.get("organization")
        if not isinstance(org, dict):
            org = {}
        company = str(
            org.get("name")
            or listing.get("company_name")
            or listing.get("company")
            or board.get("company")
            or board.get("slug")
            or "Unknown"
        ).strip()
        company_slug = str(
            org.get("slug")
            or listing.get("company_slug")
            or org.get("id")
            or ""
        ).strip()

        job_id = detail.get("id") if detail.get("id") is not None else listing.get("id")
        slug = str(
            detail.get("slug")
            or listing.get("slug")
            or (f"{job_id}" if job_id is not None else "")
        ).strip()

        locations = _dedupe_strings(
            _as_location_list(detail.get("locations"))
            + _as_location_list(listing.get("locations"))
            + _as_location_list(listing.get("searchableLocations"))
            + _as_location_list(listing.get("locationDetails"))
        )
        location = ", ".join(locations)
        work_mode = _work_mode(
            detail.get("workMode")
            or listing.get("workMode")
            or listing.get("work_mode")
        )
        if not location and work_mode == RemoteMode.REMOTE:
            location = "Remote"

        location_blob = " ".join(
            locations
            + [
                str(detail.get("workMode") or listing.get("workMode") or ""),
                str(listing.get("searchableLocations") or ""),
                str(detail.get("location") or listing.get("location") or ""),
            ]
        )
        if not location_blob.strip() or (
            not _matches_keywords(location_blob, location_keywords)
            and work_mode != RemoteMode.REMOTE
        ):
            return None

        if company_slug and slug:
            job_url = f"{origin}/companies/{quote(company_slug, safe='')}/jobs/{quote(slug, safe='')}"
        elif slug:
            job_url = f"{board_url.rstrip('/')}/{quote(slug, safe='')}"
        else:
            job_url = board_url
        apply_url = str(
            detail.get("url")
            or listing.get("url")
            or listing.get("apply_url")
            or listing.get("application_url")
            or job_url
        ).strip()

        description_html = str(
            detail.get("description")
            or detail.get("descriptionHtml")
            or listing.get("description")
            or listing.get("descriptionHtml")
            or ""
        )
        description_text = strip_html(description_html)

        posted = (
            detail.get("postedAt")
            or detail.get("createdAt")
            or listing.get("postedAt")
            or listing.get("published_at")
            or listing.get("createdAt")
        )
        deadline = detail.get("expiresAt") or detail.get("closesAt") or listing.get("closesAt")

        raw_types = detail.get("employmentTypes") or listing.get("employmentTypes")
        if isinstance(raw_types, list):
            employment_type = ", ".join(str(t) for t in raw_types if t) or None
        elif raw_types:
            employment_type = str(raw_types)
        else:
            employment_type = (
                detail.get("employmentType")
                or listing.get("employmentType")
                or listing.get("employment_type")
            )
            employment_type = str(employment_type) if employment_type else None

        skills: list[str] = []
        raw_skills = detail.get("skills") or listing.get("skills")
        if isinstance(raw_skills, list):
            for skill in raw_skills:
                if isinstance(skill, dict):
                    name = skill.get("name") or skill.get("label")
                    if name:
                        skills.append(str(name))
                elif skill:
                    skills.append(str(skill))

        remote_mode = work_mode or detect_remote_mode(location, title, description_text)
        vendor, ats_slug, ats_job_id = extract_ats_identity(apply_url)
        if not vendor:
            vendor, ats_slug, ats_job_id = extract_ats_identity(job_url)

        external_id = str(job_id) if job_id is not None else (slug or apply_url or title)
        if not external_id:
            return None

        raw_payload: dict[str, Any] = dict(listing)
        if detail:
            raw_payload["detail"] = detail
        if detail_requested:
            raw_payload["_detail_requested"] = True

        return RawJob(
            source_id=self.source_id,
            source_kind=self.kind,
            external_id=external_id,
            url=job_url,
            apply_url=apply_url,
            title=title,
            company=company,
            location=location,
            remote_mode=remote_mode,
            employment_type=employment_type,
            salary_min=(
                float(detail["compensationAmountMinCents"]) / 100.0
                if isinstance(detail.get("compensationAmountMinCents"), (int, float))
                else None
            ),
            salary_max=(
                float(detail["compensationAmountMaxCents"]) / 100.0
                if isinstance(detail.get("compensationAmountMaxCents"), (int, float))
                else None
            ),
            salary_currency=(
                str(detail.get("compensationCurrency"))
                if detail.get("compensationCurrency")
                else None
            ),
            salary_period=(
                str(detail.get("compensationPeriod"))
                if detail.get("compensationPeriod")
                and str(detail.get("compensationPeriod")) != "period_not_defined"
                else None
            ),
            posted_at=to_iso(posted),
            deadline_at=to_iso(deadline),
            description_html=description_html or None,
            description_text=description_text,
            skills=skills,
            ats_vendor=vendor,
            ats_slug=ats_slug,
            ats_job_id=ats_job_id,
            is_direct_employer=True,
            raw_payload=raw_payload,
        )

    def fetch(self) -> list[RawJob]:
        jobs: list[RawJob] = []
        seen_ids: set[str] = set()
        max_keywords = int(self.config.get("max_keywords") or 0)
        max_detail_fetches = int(self.config.get("max_detail_fetches") or 0)

        for board in self._boards():
            board_url = str(board.get("board_url") or board.get("url") or "").strip()
            if not board_url:
                continue
            parts = urlsplit(board_url)
            if not parts.scheme or not parts.netloc:
                raise SourceError(f"invalid Getro board URL: {board_url}")
            origin = f"{parts.scheme}://{parts.netloc}"

            build_id = self._discover_build_id(board_url)
            keywords = self._keywords(board)
            if max_keywords > 0:
                keywords = keywords[:max_keywords]
            location_keywords = self._location_keywords(board)
            fetch_details = bool(board.get("fetch_details", True))
            detail_count = 0
            attempted_detail_keys: set[str] = set()

            for keyword in keywords:
                query = urlencode({"q": keyword})
                data_url = f"{origin}/_next/data/{quote(build_id, safe='')}/jobs.json?{query}"
                response = self.fetcher.get(
                    data_url, headers={"Accept": "application/json"}
                )
                try:
                    payload = response.json()
                except Exception as exc:
                    raise SourceError(
                        f"Getro invalid JSON for {board_url} q={keyword!r}: {exc}"
                    ) from exc

                for listing in _extract_found_jobs(payload):
                    job_id = listing.get("id")
                    slug = str(listing.get("slug") or "").strip()
                    dedupe_key = str(job_id) if job_id is not None else slug
                    if not dedupe_key or dedupe_key in seen_ids:
                        continue

                    # Skip obviously out-of-region listing cards before
                    # spending a detail request (detail rarely adds locations
                    # not already present on the listing).
                    listing_locations = _dedupe_strings(
                        _as_location_list(listing.get("locations"))
                        + _as_location_list(listing.get("searchableLocations"))
                        + _as_location_list(listing.get("locationDetails"))
                    )
                    listing_mode = _work_mode(
                        listing.get("workMode") or listing.get("work_mode")
                    )
                    listing_location_blob = " ".join(
                        listing_locations
                        + [
                            str(listing.get("workMode") or listing.get("work_mode") or ""),
                            str(listing.get("searchableLocations") or ""),
                            str(listing.get("location") or ""),
                        ]
                    )
                    if (
                        listing_location_blob.strip()
                        and not _matches_keywords(
                            listing_location_blob, location_keywords
                        )
                        and listing_mode != RemoteMode.REMOTE
                    ):
                        continue

                    org = listing.get("organization")
                    if not isinstance(org, dict):
                        org = {}
                    company_slug = str(
                        org.get("slug")
                        or listing.get("company_slug")
                        or org.get("id")
                        or ""
                    ).strip()

                    detail: dict[str, Any] = {}
                    detail_requested = False
                    detail_key = f"{company_slug}\0{slug}" if company_slug and slug else ""
                    if (
                        fetch_details
                        and company_slug
                        and slug
                        and detail_key not in attempted_detail_keys
                        and (max_detail_fetches <= 0 or detail_count < max_detail_fetches)
                    ):
                        attempted_detail_keys.add(detail_key)
                        detail_requested = True
                        detail_count += 1
                        try:
                            detail = self._fetch_detail(
                                origin, build_id, company_slug, slug
                            )
                        except Exception as exc:
                            logger.debug(
                                "Getro detail fetch failed for %s/%s: %s",
                                company_slug,
                                slug,
                                exc,
                            )

                    job = self._build_job(
                        board=board,
                        board_url=board_url,
                        origin=origin,
                        listing=listing,
                        detail=detail,
                        detail_requested=detail_requested,
                        location_keywords=location_keywords,
                    )
                    if job is None:
                        continue
                    # Build job before marking as seen so non-matching
                    # locations do not suppress a later keyword match.
                    seen_ids.add(dedupe_key)
                    jobs.append(job)

        return jobs


GetroVCSource = GetroVcSource
GetroVCSourceAdapter = GetroVcSource
