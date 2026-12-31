"""Australian government, university-adjacent and economics/research job feeds.

All adapters are zero-token HTTP/JSON/HTML sources built on the shared
SSRF-safe :class:`~jobsearch.ingest.base.HttpFetcher`:

* IWorkForSA modern JSON API (cookie warm-up + ``X-IWFSA-Modern: 1``)
* Effective Altruism Opportunities JSON API
* 80,000 Hours public Algolia index
* PREDOC economics pre-doctoral / RA listings (BeautifulSoup)
* Forecasting Research Institute careers page (BeautifulSoup)
* micro1 optional AI-expert marketplace API (opt-in, disabled by default)
"""

from __future__ import annotations

import hashlib
import logging
import re
from urllib.parse import quote, urljoin

from bs4 import BeautifulSoup

from jobsearch.canonical import extract_ats_identity
from jobsearch.ingest.base import (
    BaseSource,
    SourceError,
    detect_remote_mode,
    parse_datetime,
    safe_float,
    strip_html,
    to_iso,
)
from jobsearch.models import RawJob

logger = logging.getLogger(__name__)

_WS_RE = re.compile(r"\s+")


def _normalize_space(text: str) -> str:
    return _WS_RE.sub(" ", text or "").strip()


def _as_str_list(value: object) -> list[str]:
    """Normalize an Algolia-style field that may be a string, list, or scalar."""
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if isinstance(value, (list, tuple, set)):
        out: list[str] = []
        for entry in value:
            if entry is None:
                continue
            text = str(entry).strip()
            if text:
                out.append(text)
        return out
    text = str(value).strip()
    return [text] if text else []


def _matches_keywords(text: str, keywords: list[str] | tuple[str, ...]) -> bool:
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


def _hash_id(value: str, length: int = 20) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:length]


_LOCATION_TERMS = (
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
    "international",
)


def _location_matches(text: str) -> bool:
    return _matches_keywords(text, _LOCATION_TERMS)


# ---------------------------------------------------------------------------
# IWorkForSA (South Australian Government modern JSON API)
# ---------------------------------------------------------------------------


class IWorkForSaSource(BaseSource):
    """Whole-of-SA Government jobs from the public BigRedSky JSON layer."""

    kind = "iworkforsa"

    DEFAULT_KEYWORDS = (
        "data",
        "analyst",
        "analysis",
        "analytics",
        "analytic",
        "economic",
        "economics",
        "economist",
        "policy",
        "finance",
        "financial",
        "reporting",
        "report",
        "research",
        "researcher",
        "statistic",
        "statistics",
        "insights",
        "evaluation",
        "modelling",
        "modeling",
        "business intelligence",
        "risk",
    )

    def _keywords(self) -> list[str]:
        values = self.config.get("keywords")
        if isinstance(values, list) and values:
            return [str(v) for v in values if str(v).strip()]
        return list(self.DEFAULT_KEYWORDS)

    def fetch(self) -> list[RawJob]:
        base_url = str(
            self.config.get("base_url") or "https://www.iworkfor.sa.gov.au"
        ).rstrip("/")
        warmup_url = str(
            self.config.get("warmup_url")
            or f"{base_url}/page.php?pageID=842"
        )
        api_url = str(
            self.config.get("api_url")
            or self.config.get("url")
            or f"{base_url}/iworkforsa/api/jobs.php"
        )
        referer = str(self.config.get("referer") or warmup_url)
        detail_template = str(
            self.config.get("detail_url_template")
            or f"{base_url}/page.php?pageID=160&AdvertID={{advert_id}}"
        )

        # Warm up the session so the NRJobBoardID cookie is set.
        warmup_response = self.fetcher.get(
            warmup_url,
            headers={
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
            },
        )
        try:
            cookies = getattr(warmup_response, "cookies", None)
            if cookies:
                self.fetcher.client.cookies.update(cookies)
        except Exception:
            pass
        response = self.fetcher.get(
            api_url,
            headers={
                "X-IWFSA-Modern": "1",
                "Accept": "application/json",
                "Referer": referer,
            },
        )
        try:
            payload = response.json()
        except Exception as exc:
            raise SourceError(f"IWorkForSA invalid JSON: {exc}") from exc

        if isinstance(payload, dict):
            raw_items = payload.get("jobs")
            if not isinstance(raw_items, list):
                raw_items = payload.get("data") or []
        elif isinstance(payload, list):
            raw_items = payload
        else:
            raw_items = []

        keywords = self._keywords()
        jobs: list[RawJob] = []
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            if not title:
                continue
            if keywords and not _matches_keywords(title, keywords):
                continue
            advert_id = item.get("advert_id") or item.get("advertId") or item.get("id")
            if advert_id is None:
                advert_url = str(item.get("url") or item.get("external_url") or "").strip()
                if not advert_url:
                    continue
                external_id = _hash_id(advert_url, 16)
                detail_url = advert_url
            else:
                external_id = str(advert_id)
                detail_url = detail_template.replace(
                    "{advert_id}", quote(str(advert_id), safe="")
                )

            locations = item.get("locations")
            if isinstance(locations, list):
                location = ", ".join(str(x) for x in locations if x)
            else:
                location = str(locations or "").strip()

            company = str(
                item.get("agency")
                or item.get("department")
                or "South Australian Government"
            ).strip()

            classification = item.get("classification")
            if isinstance(classification, list):
                classification_text = ", ".join(str(c) for c in classification if c)
            else:
                classification_text = str(classification or "")

            description_parts = [p for p in (title, company, location, classification_text) if p]
            description_text = strip_html("\n".join(description_parts))

            posted = item.get("posted_at") or item.get("postedAt")
            deadline = item.get("closes_at") or item.get("closesAt")
            remote_mode = detect_remote_mode(location, title)

            jobs.append(
                RawJob(
                    source_id=self.source_id,
                    source_kind=self.kind,
                    external_id=external_id,
                    url=detail_url,
                    apply_url=detail_url,
                    title=title,
                    company=company,
                    location=location,
                    remote_mode=remote_mode,
                    employment_type=classification_text or None,
                    posted_at=to_iso(posted),
                    deadline_at=to_iso(deadline),
                    description_text=description_text,
                    ats_vendor="iworkforsa",
                    ats_slug="sa",
                    ats_job_id=external_id,
                    is_direct_employer=True,
                    raw_payload=item,
                )
            )
        return jobs


# ---------------------------------------------------------------------------
# Effective Altruism Opportunities JSON API
# ---------------------------------------------------------------------------


class EaOpportunitiesSource(BaseSource):
    kind = "ea_opportunities"

    DEFAULT_URL = "https://www.effectivealtruism.org/api/opportunities"
    DEFAULT_TYPES = (
        "full-time",
        "part-time",
        "contract",
        "internship",
        "fellowship",
        "research",
        "researcher",
        "job",
    )

    def _accepted_types(self) -> tuple[str, ...]:
        values = self.config.get("accepted_types") or self.config.get("opportunity_types")
        if isinstance(values, list) and values:
            return tuple(str(v).strip().lower() for v in values if str(v).strip())
        return self.DEFAULT_TYPES

    def fetch(self) -> list[RawJob]:
        url = str(self.config.get("url") or self.DEFAULT_URL)
        response = self.fetcher.get(
            url, headers={"Accept": "application/json"}
        )
        try:
            payload = response.json()
        except Exception as exc:
            raise SourceError(f"EA opportunities invalid JSON: {exc}") from exc

        if isinstance(payload, dict):
            raw_items = (
                payload.get("opportunities")
                or payload.get("data")
                or payload.get("items")
                or []
            )
        elif isinstance(payload, list):
            raw_items = payload
        else:
            raw_items = []

        accepted_types = self._accepted_types()
        jobs: list[RawJob] = []
        seen: set[str] = set()
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            if not title:
                continue

            location = str(item.get("location") or "").strip()
            countries = item.get("officeCountries") or []
            regions = item.get("officeRegions") or []
            office_remote = item.get("remote") or []
            if isinstance(countries, str):
                countries = [countries]
            if isinstance(regions, str):
                regions = [regions]
            if isinstance(office_remote, str):
                office_remote = [office_remote]
            location_blob = " ".join(
                [location]
                + [str(x) for x in countries]
                + [str(x) for x in regions]
                + [str(x) for x in office_remote]
            )
            if not _location_matches(location_blob):
                continue

            types = item.get("opportunityTypes") or []
            if isinstance(types, str):
                types = [types]
            type_lows = {str(t).strip().lower() for t in types if str(t).strip()}
            type_match = bool(type_lows & set(accepted_types))
            research_match = "research" in title.lower()
            if not (type_match or research_match):
                continue

            apply_url = str(
                item.get("applicationLink")
                or item.get("applicationUrl")
                or item.get("url")
                or ""
            ).strip()
            external_id = str(item.get("id") or "").strip()
            if not apply_url:
                if not external_id:
                    continue
                apply_url = f"https://www.effectivealtruism.org/opportunities/{external_id}"
            if not external_id:
                external_id = _hash_id(apply_url, 20)

            if external_id in seen:
                continue
            seen.add(external_id)

            orgs = item.get("organizations")
            company = ""
            if isinstance(orgs, list) and orgs:
                first = orgs[0]
                if isinstance(first, dict):
                    company = str(first.get("name") or "").strip()
                elif isinstance(first, str):
                    company = first.strip()
            if not company:
                org_list = item.get("organization")
                if isinstance(org_list, list) and org_list:
                    company = str(org_list[0] or "").strip()
                elif isinstance(org_list, str):
                    company = org_list.strip()
            if not company:
                company = "Effective Altruism Opportunities"

            description = str(item.get("description") or "")
            description_text = strip_html(description)
            posted = item.get("createdAt") or item.get("postedAt")
            deadline = item.get("applicationDeadline") or item.get("deadline")

            vendor, ats_slug, ats_job_id = extract_ats_identity(apply_url)
            skills = item.get("skillSet") if isinstance(item.get("skillSet"), list) else []

            jobs.append(
                RawJob(
                    source_id=self.source_id,
                    source_kind=self.kind,
                    external_id=external_id,
                    url=apply_url,
                    apply_url=apply_url,
                    title=title,
                    company=company,
                    location=location,
                    remote_mode=detect_remote_mode(
                        location, " ".join(str(x) for x in office_remote), title
                    ),
                    employment_type=", ".join(str(t) for t in types) or None,
                    posted_at=to_iso(posted),
                    deadline_at=to_iso(deadline),
                    description_html=description if "<" in description else None,
                    description_text=description_text,
                    skills=[str(s) for s in skills if s],
                    ats_vendor=vendor,
                    ats_slug=ats_slug,
                    ats_job_id=ats_job_id,
                    is_direct_employer=False,
                    raw_payload=item,
                )
            )
        return jobs


# ---------------------------------------------------------------------------
# 80,000 Hours public Algolia index
# ---------------------------------------------------------------------------


class EightyKHoursSource(BaseSource):
    kind = "eightyk_hours"

    DEFAULT_APP_ID = "W6KM1UDIB3"
    DEFAULT_API_KEY = "d1d7f2c8696e7b36837d5ed337c4a319"
    DEFAULT_INDEX = "jobs_prod"
    DEFAULT_QUERIES = (
        "research assistant",
        "economics",
        "data analyst",
        "policy analyst",
        "economic research",
        "finance analyst",
    )

    def _queries(self) -> list[str]:
        for key in ("queries", "keywords"):
            values = self.config.get(key)
            if isinstance(values, list) and values:
                return [str(v).strip() for v in values if str(v).strip()]
        return list(self.DEFAULT_QUERIES)

    def fetch(self) -> list[RawJob]:
        app_id = str(self.config.get("app_id") or self.DEFAULT_APP_ID)
        api_key = str(self.config.get("api_key") or self.DEFAULT_API_KEY)
        index = str(self.config.get("index") or self.DEFAULT_INDEX)
        endpoint = str(
            self.config.get("endpoint")
            or f"https://{app_id}-dsn.algolia.net/1/indexes/{index}/query"
        )
        hits_per_page = int(self.config.get("hits_per_page") or 50)
        max_pages = max(1, int(self.config.get("max_pages") or 5))
        headers = {
            "X-Algolia-Application-Id": app_id,
            "X-Algolia-API-Key": api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        filter_locations = bool(self.config.get("filter_locations", True))

        jobs: list[RawJob] = []
        seen: set[str] = set()
        for query in self._queries():
            for page in range(max_pages):
                body: dict[str, object] = {
                    "query": query,
                    "hitsPerPage": hits_per_page,
                }
                if page > 0:
                    body["page"] = page
                response = self.fetcher.post(
                    endpoint,
                    json=body,
                    headers=headers,
                )
                try:
                    payload = response.json()
                except Exception as exc:
                    raise SourceError(f"80,000 Hours invalid JSON: {exc}") from exc
                hits = payload.get("hits") if isinstance(payload, dict) else payload
                if not isinstance(hits, list):
                    break
                for hit in hits:
                    if not isinstance(hit, dict):
                        continue
                    title = str(hit.get("title") or "").strip()
                    if not title:
                        continue
                    external_id = str(
                        hit.get("objectID")
                        or hit.get("id_external_80_000_hours")
                        or ""
                    ).strip()
                    if not external_id:
                        continue
                    if external_id in seen:
                        continue

                    locations: list[str] = []
                    for key in ("tags_location_80k", "card_locations", "tags_city"):
                        locations.extend(_as_str_list(hit.get(key)))
                    locations.extend(_as_str_list(hit.get("tags_country")))
                    loc_types = _as_str_list(hit.get("tags_location_type"))
                    locations.extend(loc_types)
                    locations = list(dict.fromkeys(locations))
                    location = ", ".join(locations)
                    location_blob = " ".join(locations)
                    if filter_locations and not _location_matches(location_blob):
                        continue

                    apply_url = str(
                        hit.get("url_external")
                        or hit.get("url")
                        or hit.get("apply_url")
                        or ""
                    ).strip()
                    if not apply_url:
                        apply_url = f"https://jobs.80000hours.org/jobs/{external_id}"

                    company = str(
                        hit.get("company_name")
                        or (
                            hit["company"].get("name")
                            if isinstance(hit.get("company"), dict)
                            else hit.get("company")
                        )
                        or "80,000 Hours"
                    ).strip() or "80,000 Hours"
                    description_html = str(
                        hit.get("description") or hit.get("description_short") or ""
                    )
                    posted = hit.get("posted_at") or hit.get("created_at")
                    deadline = hit.get("closes_at")
                    skills = (
                        hit.get("tags_skill")
                        if isinstance(hit.get("tags_skill"), list)
                        else []
                    )
                    vendor, ats_slug, ats_job_id = extract_ats_identity(apply_url)
                    remote_mode = detect_remote_mode(
                        location, " ".join(loc_types), title
                    )

                    seen.add(external_id)
                    jobs.append(
                        RawJob(
                            source_id=self.source_id,
                            source_kind=self.kind,
                            external_id=external_id,
                            url=apply_url,
                            apply_url=apply_url,
                            title=title,
                            company=company,
                            location=location,
                            remote_mode=remote_mode,
                            posted_at=to_iso(posted),
                            deadline_at=to_iso(deadline),
                            description_html=description_html or None,
                            description_text=strip_html(description_html),
                            skills=[str(s) for s in skills if s],
                            ats_vendor=vendor,
                            ats_slug=ats_slug,
                            ats_job_id=ats_job_id,
                            is_direct_employer=False,
                            raw_payload=hit,
                        )
                    )

                raw_nb_pages = (
                    payload.get("nbPages") if isinstance(payload, dict) else None
                )
                if isinstance(raw_nb_pages, int) and raw_nb_pages > 0:
                    total_pages = raw_nb_pages
                else:
                    raw_nb_hits = (
                        payload.get("nbHits") if isinstance(payload, dict) else None
                    )
                    if isinstance(raw_nb_hits, int) and raw_nb_hits > 0:
                        total_pages = (
                            raw_nb_hits + hits_per_page - 1
                        ) // hits_per_page
                    else:
                        total_pages = 1
                if not hits or page + 1 >= total_pages:
                    break
        return jobs


# ---------------------------------------------------------------------------
# PREDOC economics pre-doctoral / RA opportunities (HTML)
# ---------------------------------------------------------------------------

_PREDOC_LABEL = (
    r"(?:Sponsoring Researchers?(?:\(s\))?|Sponsoring Institutions?|"
    r"Fields? of Research|Deadline|Location|Salary|Eligibility|Start Date|"
    r"Duration|Contact)"
)


def _extract_field(text: str, target: str) -> str:
    pattern = re.compile(
        rf"{target}\s*:?\s*(.*?)(?=\s+{_PREDOC_LABEL}\s*:|\Z)",
        re.IGNORECASE,
    )
    match = pattern.search(text or "")
    if not match:
        return ""
    return _normalize_space(match.group(1)).strip(" |")


class PredocSource(BaseSource):
    kind = "predoc"

    DEFAULT_URL = "https://www.predoc.org/opportunities"
    DEFAULT_KEYWORDS = (
        "research",
        "predoc",
        "pre-doc",
        "pre-doctoral",
        "predoctoral",
        "econom",
        "data",
        "financ",
        "statistic",
        "econometric",
        "policy",
        "analyst",
        "quantitativ",
        "assistant",
    )

    def _urls(self) -> list[str]:
        urls = self.config.get("urls")
        if isinstance(urls, list) and urls:
            return [str(u) for u in urls if str(u).strip()]
        return [str(self.config.get("url") or self.DEFAULT_URL)]

    def _keywords(self) -> list[str]:
        values = self.config.get("keywords")
        if isinstance(values, list):
            return [str(v) for v in values if str(v).strip()]
        return list(self.DEFAULT_KEYWORDS)

    def _parse_page(self, url: str, html_text: str, keywords: list[str]) -> list[RawJob]:
        soup = BeautifulSoup(html_text, "html.parser")
        containers = soup.select("div.copy")
        if not containers:
            # Fallback: h2 headings inside generic containers.
            containers = [h2.find_parent() or h2 for h2 in soup.find_all("h2")]
        jobs: list[RawJob] = []
        for container in containers:
            h2 = container.find("h2")
            if h2 is None:
                continue
            title = _normalize_space(h2.get_text(" ", strip=True))
            if not title:
                continue
            anchor = h2.find("a", href=True) or container.find("a", href=True)
            href = str(anchor.get("href") or "").strip() if anchor else ""
            if not href:
                continue
            apply_url = urljoin(url, href)
            swiss = container.select_one(".swiss-text")
            if swiss is None:
                swiss = container
            # Avoid duplicating the title from the sr-only icon link.
            for icon in swiss.select("a.icon"):
                icon.decompose()
            description_text = strip_html(str(swiss))
            text_flat = _normalize_space(swiss.get_text(" ", strip=True))

            institution = _extract_field(text_flat, r"Sponsoring Institutions?")
            fields = _extract_field(text_flat, r"Fields? of Research")
            deadline_raw = _extract_field(text_flat, r"Deadline")
            location_raw = _extract_field(text_flat, r"Location")

            filter_blob = " ".join([title, fields, institution])
            if keywords and not _matches_keywords(filter_blob, keywords):
                continue

            company = institution or "PREDOC"
            location = location_raw
            if not location and re.search(r"\bremote\b", text_flat, re.IGNORECASE):
                location = "Remote"
            deadline = None
            if deadline_raw and deadline_raw.lower() not in ("rolling", "ongoing", "n/a"):
                deadline = parse_datetime(deadline_raw)

            external_id = _hash_id(apply_url, 20)
            jobs.append(
                RawJob(
                    source_id=self.source_id,
                    source_kind=self.kind,
                    external_id=external_id,
                    url=apply_url,
                    apply_url=apply_url,
                    title=title,
                    company=company,
                    location=location,
                    remote_mode=detect_remote_mode(location, text_flat, title),
                    posted_at=None,
                    deadline_at=deadline.replace(microsecond=0).isoformat()
                    if deadline
                    else None,
                    description_text=description_text,
                    is_direct_employer=False,
                    raw_payload={
                        "url": apply_url,
                        "institution": institution,
                        "fields": fields,
                        "deadline": deadline_raw,
                        "location": location_raw,
                        "description": description_text,
                    },
                )
            )
        return jobs

    def fetch(self) -> list[RawJob]:
        jobs: list[RawJob] = []
        seen: set[str] = set()
        keywords = self._keywords()
        for url in self._urls():
            response = self.fetcher.get(
                url,
                headers={
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
                },
            )
            for job in self._parse_page(url, response.text, keywords):
                if job.external_id in seen:
                    continue
                seen.add(job.external_id)
                jobs.append(job)
        return jobs


# ---------------------------------------------------------------------------
# Forecasting Research Institute careers (WordPress HTML)
# ---------------------------------------------------------------------------


class FriCareersSource(BaseSource):
    kind = "fri_careers"

    DEFAULT_URL = "https://forecastingresearch.org/careers"

    def _keywords(self) -> list[str]:
        values = self.config.get("keywords")
        if isinstance(values, list):
            return [str(v) for v in values if str(v).strip()]
        return []

    def fetch(self) -> list[RawJob]:
        url = str(self.config.get("url") or self.DEFAULT_URL)
        response = self.fetcher.get(
            url,
            headers={
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
            },
        )
        base = str(response.url or url)
        soup = BeautifulSoup(response.text, "html.parser")
        items = soup.select("div.item")
        if not items:
            items = [
                a.find_parent("div")
                for a in soup.select('a[href*="/careers/"]')
                if a.find_parent("div") is not None
            ]
            items = list(dict.fromkeys(items))

        fetch_details = bool(self.config.get("fetch_details", False))
        keywords = self._keywords()
        company = str(self.config.get("company") or "Forecasting Research Institute")
        jobs: list[RawJob] = []
        seen: set[str] = set()

        for item in items:
            anchor = item.find("a", href=True)
            if anchor is None:
                continue
            href = str(anchor.get("href") or "").strip()
            if not href or "/careers/" not in href:
                continue
            detail_url = urljoin(base, href)
            if detail_url.rstrip("/").endswith("/careers"):
                continue
            title_node = item.select_one(".title")
            title = _normalize_space(
                title_node.get_text(" ", strip=True) if title_node else anchor.get_text(" ", strip=True)
            )
            if not title:
                continue
            tags = [
                _normalize_space(li.get_text(" ", strip=True))
                for li in item.select("ul.tags li")
                if _normalize_space(li.get_text(" ", strip=True))
            ]
            if keywords and not _matches_keywords(" ".join([title] + tags), keywords):
                continue

            external_id = detail_url.rstrip("/").rsplit("/", 1)[-1]
            if not external_id:
                external_id = _hash_id(detail_url, 20)
            if external_id in seen:
                continue

            description_html = ""
            if fetch_details:
                try:
                    detail_response = self.fetcher.get(
                        detail_url,
                        headers={
                            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
                        },
                    )
                    detail_soup = BeautifulSoup(detail_response.text, "html.parser")
                    content = detail_soup.select_one(".content")
                    if content is not None:
                        description_html = str(content)
                    else:
                        h1 = detail_soup.find("h1")
                        if h1:
                            title = _normalize_space(h1.get_text(" ", strip=True)) or title
                except Exception as exc:
                    logger.debug("FRI detail fetch failed for %s: %s", detail_url, exc)
            description_text = strip_html(description_html)

            location = "Remote" if any("remote" in t.lower() for t in tags) else ""
            employment_tags = [
                t
                for t in tags
                if t.lower()
                in (
                    "part time",
                    "part-time",
                    "full time",
                    "full-time",
                    "contract",
                    "contractor",
                    "casual",
                    "internship",
                )
            ]
            employment_type = ", ".join(employment_tags) if employment_tags else None

            seen.add(external_id)
            jobs.append(
                RawJob(
                    source_id=self.source_id,
                    source_kind=self.kind,
                    external_id=external_id,
                    url=detail_url,
                    apply_url=detail_url,
                    title=title,
                    company=company,
                    location=location,
                    remote_mode=detect_remote_mode(location, " ".join(tags), title, description_text),
                    employment_type=employment_type,
                    posted_at=None,
                    description_html=description_html or None,
                    description_text=description_text,
                    is_direct_employer=True,
                    raw_payload={
                        "url": detail_url,
                        "tags": tags,
                        "description": description_text,
                    },
                )
            )
        return jobs


# ---------------------------------------------------------------------------
# micro1 optional AI-expert marketplace API (opt-in)
# ---------------------------------------------------------------------------


class Micro1Source(BaseSource):
    kind = "micro1"

    DEFAULT_URL = "https://prod-api.micro1.ai/api/v1/job/portal"
    DEFAULT_KEYWORDS = (
        "data",
        "economics",
        "economic",
        "finance",
        "financial",
        "research",
        "analyst",
        "analysis",
        "policy",
        "business",
        "statistics",
        "accounting",
        "audit",
    )

    def fetch(self) -> list[RawJob]:
        url = str(self.config.get("url") or self.DEFAULT_URL)
        limit = int(self.config.get("limit") or 100)
        max_pages = int(self.config.get("max_pages") or 1)
        filters = self.config.get("filters")
        body_filters = (
            filters
            if isinstance(filters, dict)
            else {"type": ["EXPERT"]}
        )
        keywords_values = self.config.get("keywords")
        if isinstance(keywords_values, list) and keywords_values:
            keywords = [str(v) for v in keywords_values if str(v).strip()]
        else:
            keywords = list(self.DEFAULT_KEYWORDS)

        jobs: list[RawJob] = []
        seen: set[str] = set()
        for page in range(1, max_pages + 1):
            response = self.fetcher.post(
                url,
                params={"page": page, "limit": limit, "keyword": ""},
                json={"action": "get_all_jobs", "filters": body_filters},
                headers={
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                },
            )
            try:
                payload = response.json()
            except Exception as exc:
                raise SourceError(f"micro1 invalid JSON: {exc}") from exc
            if isinstance(payload, dict):
                raw_items = payload.get("data") or payload.get("jobs") or []
            elif isinstance(payload, list):
                raw_items = payload
            else:
                raw_items = []
            if not isinstance(raw_items, list) or not raw_items:
                break
            for item in raw_items:
                if not isinstance(item, dict):
                    continue
                job_id = str(item.get("job_id") or item.get("id") or "").strip()
                title = str(item.get("job_name") or item.get("title") or "").strip()
                if not job_id or not title:
                    continue
                if job_id in seen:
                    continue
                skills_raw = item.get("skills") if isinstance(item.get("skills"), list) else []
                skills = [str(s) for s in skills_raw if s]
                blob = " ".join(
                    [title, str(item.get("domain_slug") or ""), " ".join(skills)]
                )
                if keywords and not _matches_keywords(blob, keywords):
                    continue
                apply_url = str(
                    item.get("apply_url")
                    or f"https://jobs.micro1.ai/post/{job_id}"
                ).strip()
                hourly = item.get("ideal_hourly_rate")
                salary_min = salary_max = None
                if isinstance(hourly, dict):
                    salary_min = safe_float(hourly.get("min"))
                    salary_max = safe_float(hourly.get("max"))
                location = str(item.get("location_type") or "").strip()
                seen.add(job_id)
                jobs.append(
                    RawJob(
                        source_id=self.source_id,
                        source_kind=self.kind,
                        external_id=job_id,
                        url=apply_url,
                        apply_url=apply_url,
                        title=title,
                        company=str(item.get("company_name") or "micro1"),
                        location=location,
                        remote_mode=detect_remote_mode(location, title),
                        employment_type=item.get("engagement_type") or "contractor",
                        salary_min=salary_min,
                        salary_max=salary_max,
                        salary_currency="USD" if (salary_min or salary_max) else None,
                        salary_period="hourly" if (salary_min or salary_max) else None,
                        posted_at=to_iso(item.get("date_posted")),
                        description_text=strip_html(
                            " ".join(
                                [title, str(item.get("domain_slug") or "")] + skills
                            )
                        ),
                        skills=skills,
                        is_direct_employer=False,
                        raw_payload=item,
                    )
                )
            if len(raw_items) < limit:
                break
        return jobs


# ---------------------------------------------------------------------------
# Composite adapter (keeps the top-level ``au_research_gov`` kind usable)
# ---------------------------------------------------------------------------

_RESEARCH_GOV_SOURCES: tuple[tuple[str, type[BaseSource]], ...] = (
    ("iworkforsa", IWorkForSaSource),
    ("ea_opportunities", EaOpportunitiesSource),
    ("eightyk_hours", EightyKHoursSource),
    ("predoc", PredocSource),
    ("fri_careers", FriCareersSource),
)


class AuResearchGovSource(BaseSource):
    kind = "au_research_gov"

    def fetch(self) -> list[RawJob]:
        nested = self.config.get("sources")
        nested = nested if isinstance(nested, dict) else {}
        jobs: list[RawJob] = []
        for name, cls in _RESEARCH_GOV_SOURCES:
            subcfg = nested.get(name, self.config.get(name))
            if not isinstance(subcfg, dict):
                continue
            if not bool(subcfg.get("enabled", True)):
                continue
            merged = {
                k: v
                for k, v in self.config.items()
                if k
                not in (
                    "sources",
                    "enabled",
                    "tier",
                    "iworkforsa",
                    "ea_opportunities",
                    "eightyk_hours",
                    "predoc",
                    "fri_careers",
                )
            }
            merged.update(subcfg)
            sub = cls(
                f"{self.source_id}:{name}",
                merged,
                fetcher=self.fetcher,
                store=self.store,
                defaults=self.defaults,
                allow_local=self.allow_local,
            )
            try:
                jobs.extend(sub.fetch())
            except Exception as exc:
                logger.warning("au_research_gov sub-source %s failed: %s", name, exc)
        return jobs


IWorkForSASource = IWorkForSaSource
EaOpportunitiesAdapter = EaOpportunitiesSource
EightyKHoursAdapter = EightyKHoursSource
PredocAdapter = PredocSource
FriCareersAdapter = FriCareersSource
Micro1Adapter = Micro1Source
AuResearchGovAdapter = AuResearchGovSource
