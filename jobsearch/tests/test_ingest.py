"""Tests for zero-token ingestion, canonicalization, dedupe, and liveness."""

from __future__ import annotations

import json
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import respx
import yaml

from jobsearch import canonical, dedupe, liveness
from jobsearch.db.store import JobStore
from jobsearch.ingest import base
from jobsearch.ingest.ats_ashby import AshbySource
from jobsearch.ingest.ats_extra import (
    BambooHRSource,
    BreezySource,
    RecruiteeSource,
    TeamtailorSource,
    WorkableSource,
)
from jobsearch.ingest.ats_greenhouse import GreenhouseSource
from jobsearch.ingest.ats_lever import LeverSource
from jobsearch.ingest.ats_workday import WorkdaySource
from jobsearch.ingest.au_research_gov import (
    EaOpportunitiesSource,
    EightyKHoursSource,
    FriCareersSource,
    IWorkForSaSource,
    Micro1Source,
    PredocSource,
)
from jobsearch.ingest.freehire import FreehireSource
from jobsearch.ingest.getro_vc import GetroVcSource
from jobsearch.ingest.imap_alerts import parse_alert_email
from jobsearch.ingest.jobspy_source import JobSpySource
from jobsearch.ingest.remote_feeds import (
    HimalayasSource,
    NoDeskSource,
    RemoteOkSource,
    WeWorkRemotelySource,
)
from jobsearch.ingest.runner import ADAPTERS, _matches_sources, build_source_specs, run_scan
from jobsearch.models import (
    LegitimacyTier,
    RawJob,
    RoleLane,
    SubmissionTier,
    Tier0Result,
)


_REAL_RESOLVE_HOST_IPS = base._resolve_host_ips


@pytest.fixture(autouse=True)
def _fast_dns(monkeypatch):
    """Avoid external DNS lookups while keeping SSRF unit tests deterministic."""
    monkeypatch.setattr(base, "_resolve_host_ips", lambda host: ("93.184.216.34",))


@pytest.fixture
def store(tmp_path):
    return JobStore(tmp_path / "state" / "jobsearch.db")


# ---------------------------------------------------------------------------
# Canonicalization
# ---------------------------------------------------------------------------


def test_canonicalize_url_strips_tracking_and_normalizes():
    raw = (
        "HTTPS://Boards.Greenhouse.io:443/quantium/jobs/123/"
        "?utm_source=email&gh_src=abc&ashby_jid=zzz&b=2&a=1#section"
    )
    assert (
        canonical.canonicalize_url(raw)
        == "https://boards.greenhouse.io/quantium/jobs/123?a=1&b=2"
    )
    assert canonical.canonicalize_url("https://example.com/jobs/1/") == "https://example.com/jobs/1"
    assert canonical.canonicalize_url("https://example.com/") == "https://example.com"
    assert (
        canonical.canonicalize_url("https://example.com/jobs/1?utm_medium=x&utm_campaign=y")
        == "https://example.com/jobs/1"
    )
    assert canonical.canonicalize_url("") == ""


def test_normalize_text_strips_corporate_suffixes_and_punctuation():
    assert canonical.normalize_text("Quantium Pty. Ltd.") == "quantium"
    assert canonical.normalize_text("Culture Amp Pty Ltd") == "culture amp"
    assert canonical.normalize_text("Acme, Inc.") == "acme"
    assert canonical.normalize_text("Foo Bar Limited") == "foo bar"
    assert canonical.normalize_text("Widgets Ltd") == "widgets"
    assert canonical.normalize_text("Nordic A/S") == "nordic"
    assert canonical.normalize_text("Danish ApS") == "danish"
    assert canonical.normalize_text("Example LLC") == "example"
    assert canonical.normalize_text("  Data   Analyst / Ops!! ") == "data analyst ops"


@pytest.mark.parametrize(
    "url,expected",
    [
        (
            "https://boards.greenhouse.io/quantium/jobs/123?gh_src=x",
            ("greenhouse", "quantium", "123"),
        ),
        (
            "https://job-boards.eu.greenhouse.io/quantium/jobs/456",
            ("greenhouse", "quantium", "456"),
        ),
        (
            "https://boards.greenhouse.io/embed/job_app?for=stripe&token=789",
            ("greenhouse", "stripe", "789"),
        ),
        ("https://jobs.ashbyhq.com/xero/abc-uuid", ("ashby", "xero", "abc-uuid")),
        ("https://jobs.eu.lever.co/spotter/lev-123", ("lever", "spotter", "lev-123")),
        (
            "https://cba.wd3.myworkdayjobs.com/en-US/CommBank_Careers/job/Sydney-NSW/Data-Analyst_REQ-9001",
            ("workday", "cba:wd3:commbank_careers", "REQ-9001"),
        ),
        (
            "https://acme.teamtailor.com/jobs/12345-data-analyst",
            ("teamtailor", "acme", "12345"),
        ),
        ("https://acme.recruitee.com/o/data-analyst", ("recruitee", "acme", "data-analyst")),
        ("https://acme.bamboohr.com/careers/42", ("bamboohr", "acme", "42")),
        ("https://acme.breezy.hr/p/abc123def-data-analyst", ("breezy", "acme", "abc123def")),
        ("https://apply.workable.com/acme/j/XYZ123/", ("workable", "acme", "XYZ123")),
        (
            "https://jobs.smartrecruiters.com/Acme/12345-data-analyst",
            ("smartrecruiters", "acme", "12345"),
        ),
        (
            "https://www.seek.com.au/job/12345678?type=standard",
            ("seek", "au", "12345678"),
        ),
        (
            "https://www.linkedin.com/jobs/view/1234567890/?trackingId=x",
            ("linkedin", "jobs", "1234567890"),
        ),
        (
            "https://au.indeed.com/viewjob?jk=abc123def&from=email",
            ("indeed", "indeed", "abc123def"),
        ),
        (
            "https://au.indeed.com/rc/clk/dl?jk=0123456789ABCDEF&from=ja",
            ("indeed", "indeed", "0123456789abcdef"),
        ),
        (
            "https://www.glassdoor.com.au/partner/jobListing.htm?pos=1&jobListingId=9876543210123&utm_source=x",
            ("glassdoor", "glassdoor", "9876543210123"),
        ),
        (
            "https://www.glassdoor.com.au/Job/data-analyst-Sydney-JV_IC123456789_KO14,44.htm",
            ("glassdoor", "glassdoor", "123456789"),
        ),
        (
            "https://www.apsjobs.gov.au/s/job-details?Id=a05OY00000SNk5FYAT",
            ("apsjobs", "apsjobs", "a05OY00000SNk5FYAT"),
        ),
        (
            "https://au.prosple.com/graduate-employers/acme-corp/jobs-internships/data-analyst?opportunityId=698064",
            ("prosple", "acme-corp", "698064"),
        ),
        (
            "https://au.prosple.com/graduate-employers/acme-corp/jobs-internships/data-analyst",
            ("prosple", "acme-corp", "data-analyst"),
        ),
        (
            "https://hatch.team/jobs/snowflake-engineer-job_3Dfwevh8dcH2Ybct6lqxmtVw144",
            ("hatch", "hatch", "3Dfwevh8dcH2Ybct6lqxmtVw144"),
        ),
        ("https://example.com/jobs/1", (None, None, None)),
    ],
)
def test_extract_ats_identity(url, expected):
    assert canonical.extract_ats_identity(url) == expected


def test_build_canonical_key_and_submission_tier():
    raw_ats = RawJob(
        source_id="s",
        source_kind="greenhouse",
        external_id="123",
        url="https://boards.greenhouse.io/quantium/jobs/123?utm_source=x",
        title="Data Analyst",
        company="Quantium",
        ats_vendor="greenhouse",
        ats_slug="quantium",
        ats_job_id="123",
    )
    key, url = canonical.build_canonical_key(raw_ats)
    assert key == "ats:greenhouse:quantium:123"
    assert url == "https://boards.greenhouse.io/quantium/jobs/123"

    raw_url_only = RawJob(
        source_id="s",
        source_kind="rss",
        external_id="x",
        url="https://example.com/jobs/99?utm_source=abc",
        title="Role",
        company="Co",
    )
    key2, url2 = canonical.build_canonical_key(raw_url_only)
    assert key2.startswith("url:")
    assert len(key2.split(":", 1)[1]) == 20
    assert url2 == "https://example.com/jobs/99"

    raw_extracted = RawJob(
        source_id="s",
        source_kind="freehire",
        external_id="fh",
        url="https://www.seek.com.au/job/55555555",
        title="Role",
        company="Co",
    )
    assert canonical.build_canonical_key(raw_extracted)[0] == "ats:seek:au:55555555"

    assert (
        canonical.classify_submission_tier("mailto:jobs@example.com", None)
        == SubmissionTier.TIER1_EMAIL
    )
    assert (
        canonical.classify_submission_tier("https://boards.greenhouse.io/acme/jobs/1", None)
        == SubmissionTier.TIER2_ATS_PREFILL
    )
    assert canonical.classify_submission_tier(None, "lever") == SubmissionTier.TIER2_ATS_PREFILL
    assert canonical.classify_submission_tier(None, "ashby") == SubmissionTier.TIER2_ATS_PREFILL
    assert canonical.classify_submission_tier(None, "workday") == SubmissionTier.TIER3_HUMAN_PACK
    assert canonical.classify_submission_tier(None, "seek") == SubmissionTier.TIER3_HUMAN_PACK
    assert canonical.classify_submission_tier(None, None) == SubmissionTier.TIER3_HUMAN_PACK


# ---------------------------------------------------------------------------
# Dedupe
# ---------------------------------------------------------------------------


def test_content_hash_and_fuzzy_duplicate():
    h1 = dedupe.content_hash("Data Analyst", "Acme Pty Ltd", "  Analyse   data ")
    h2 = dedupe.content_hash("Data Analyst!", "ACME", "Analyse data")
    assert h1 == h2
    assert h1 != dedupe.content_hash("Data Analyst", "Acme", "Different description")

    assert dedupe.is_fuzzy_duplicate(
        "Acme Pty Ltd", "Data Analyst", "ACME", "Data Analyst (Remote)"
    )
    assert dedupe.is_fuzzy_duplicate(
        "Culture Amp", "Reporting Analyst", "Culture Amp Pty Ltd", "Reporting Analyst"
    )
    assert not dedupe.is_fuzzy_duplicate("Acme", "Data Analyst", "Other Co", "Data Analyst")
    assert not dedupe.is_fuzzy_duplicate(
        "Acme", "Data Analyst", "Acme", "Software Engineer"
    )


# ---------------------------------------------------------------------------
# Ingestion adapters
# ---------------------------------------------------------------------------


def test_greenhouse_adapter():
    payload = {
        "jobs": [
            {
                "id": 123,
                "title": "Data Analyst",
                "absolute_url": "https://boards.greenhouse.io/quantium/jobs/123",
                "location": {"name": "Sydney, NSW"},
                "content": "&lt;p&gt;Analyse data &amp;amp; build dashboards&lt;/p&gt;",
                "updated_at": "2026-12-30T10:00:00-05:00",
                "first_published": "2026-12-29T10:00:00-05:00",
            }
        ]
    }
    with respx.mock(assert_all_called=True) as mock:
        mock.get(
            "https://boards-api.greenhouse.io/v1/boards/quantium/jobs?content=true"
        ).mock(return_value=httpx.Response(200, json=payload))
        src = GreenhouseSource(
            "greenhouse:quantium",
            {"slug": "quantium", "company": "Quantium", "rate_limit_rpm": 0},
        )
        try:
            jobs = src.fetch()
        finally:
            src.close()
    assert len(jobs) == 1
    job = jobs[0]
    assert job.external_id == "123"
    assert job.company == "Quantium"
    assert job.location == "Sydney, NSW"
    assert job.description_text == "Analyse data & build dashboards"
    assert job.ats_vendor == "greenhouse"
    assert job.ats_slug == "quantium"
    assert job.ats_job_id == "123"
    assert job.posted_at is not None


def test_ashby_adapter():
    payload = {
        "jobs": [
            {
                "id": "uuid-1",
                "title": "Insights Officer",
                "location": "Sydney",
                "isRemote": False,
                "publishedAt": "2026-12-30T01:02:03Z",
                "descriptionHtml": "<p>Build reports</p>",
                "jobUrl": "https://jobs.ashbyhq.com/xero/uuid-1",
                "applyUrl": "https://jobs.ashbyhq.com/xero/uuid-1/application",
            }
        ]
    }
    with respx.mock(assert_all_called=True) as mock:
        mock.get(
            "https://api.ashbyhq.com/posting-api/job-board/xero?includeCompensation=true"
        ).mock(return_value=httpx.Response(200, json=payload))
        src = AshbySource(
            "ashby:xero", {"slug": "xero", "company": "Xero", "rate_limit_rpm": 0}
        )
        try:
            jobs = src.fetch()
        finally:
            src.close()
    assert len(jobs) == 1
    job = jobs[0]
    assert job.title == "Insights Officer"
    assert job.description_text == "Build reports"
    assert job.ats_vendor == "ashby"
    assert job.ats_slug == "xero"
    assert job.ats_job_id == "uuid-1"


def test_lever_adapter():
    payload = [
        {
            "id": "lev-1",
            "text": "Reporting Analyst",
            "categories": {"location": "Sydney, Australia", "commitment": "Full-time"},
            "createdAt": 1767100000000,
            "hostedUrl": "https://jobs.lever.co/palantir/lev-1",
            "applyUrl": "https://jobs.lever.co/palantir/lev-1/apply",
            "description": "<p>SQL and BI</p>",
            "descriptionPlain": "SQL and BI",
            "lists": [{"text": "Requirements", "content": "<li>SQL</li>"}],
        }
    ]
    with respx.mock(assert_all_called=True) as mock:
        mock.get(
            "https://api.lever.co/v0/postings/palantir?mode=json"
        ).mock(return_value=httpx.Response(200, json=payload))
        src = LeverSource(
            "lever:palantir", {"slug": "palantir", "company": "Palantir", "rate_limit_rpm": 0}
        )
        try:
            jobs = src.fetch()
        finally:
            src.close()
    assert len(jobs) == 1
    job = jobs[0]
    assert job.title == "Reporting Analyst"
    assert job.employment_type == "Full-time"
    assert "SQL" in job.description_text
    assert job.ats_vendor == "lever"
    assert job.ats_job_id == "lev-1"


def test_workday_adapter():
    list_url = (
        "https://cba.wd3.myworkdayjobs.com/wday/cxs/cba/CommBank_Careers/jobs"
    )
    detail_url = (
        "https://cba.wd3.myworkdayjobs.com/wday/cxs/cba/CommBank_Careers"
        "/job/Sydney-NSW/Data-Coordinator_REQ-9001"
    )
    listing = {
        "total": 1,
        "jobPostings": [
            {
                "title": "Data Coordinator",
                "externalPath": "/job/Sydney-NSW/Data-Coordinator_REQ-9001",
                "locationsText": "Sydney, NSW",
                "postedOn": "Posted Today",
                "bulletFields": ["REQ-9001"],
            }
        ],
    }
    detail = {
        "jobPostingInfo": {
            "title": "Data Coordinator",
            "jobDescription": "<p>Work with data</p>",
            "location": "Sydney, NSW",
            "startDate": "2026-12-30",
            "timeType": "Full time",
            "jobReqId": "REQ-9001",
        }
    }
    with respx.mock(assert_all_called=True) as mock:
        mock.post(list_url).mock(return_value=httpx.Response(200, json=listing))
        mock.get(detail_url).mock(return_value=httpx.Response(200, json=detail))
        src = WorkdaySource(
            "workday:cba",
            {
                "tenant": "cba",
                "shard": "wd3",
                "site": "CommBank_Careers",
                "company": "Commonwealth Bank",
                "rate_limit_rpm": 0,
            },
        )
        try:
            jobs = src.fetch()
        finally:
            src.close()
    assert len(jobs) == 1
    job = jobs[0]
    assert job.title == "Data Coordinator"
    assert job.description_text == "Work with data"
    assert job.ats_vendor == "workday"
    assert job.ats_job_id == "REQ-9001"
    assert "REQ-9001" in job.url


def test_teamtailor_rss_pagination_repeat_guard():
    rss_page_1 = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">
      <channel>
        <title>Acme Jobs</title>
        <atom:link rel="next" href="https://acme.teamtailor.com/jobs.rss?page=2" />
        <item>
          <title>Data Analyst</title>
          <link>https://acme.teamtailor.com/jobs/111-data-analyst</link>
          <guid>tt-111</guid>
          <pubDate>Wed, 30 Dec 2026 10:00:00 +0000</pubDate>
          <description><![CDATA[<p>Analyse data</p>]]></description>
          <location>Sydney</location>
        </item>
      </channel>
    </rss>"""
    rss_page_2 = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">
      <channel>
        <title>Acme Jobs</title>
        <atom:link rel="next" href="https://acme.teamtailor.com/jobs.rss" />
        <item>
          <title>Data Quality Officer</title>
          <link>https://acme.teamtailor.com/jobs/222-data-quality</link>
          <guid>tt-222</guid>
          <pubDate>Wed, 30 Dec 2026 11:00:00 +0000</pubDate>
          <description><![CDATA[<p>Check quality</p>]]></description>
        </item>
      </channel>
    </rss>"""
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(url__regex=r"https://acme\.teamtailor\.com/jobs\.rss.*")
        route.side_effect = [
            httpx.Response(200, text=rss_page_1),
            httpx.Response(200, text=rss_page_2),
            httpx.Response(200, text=rss_page_1),
        ]
        src = TeamtailorSource(
            "teamtailor:acme",
            {"slug": "acme", "company": "Acme", "max_pages": 10, "rate_limit_rpm": 0},
        )
        try:
            jobs = src.fetch()
        finally:
            src.close()
        # page 2 links back to page 1 (visited page) -> loop guard stops at 2 pages.
        assert route.call_count == 2
    assert {j.external_id for j in jobs} == {"tt-111", "tt-222"}
    assert all(j.ats_vendor == "teamtailor" for j in jobs)


def test_teamtailor_rss_repeated_content_guard():
    rss = """<?xml version="1.0"?>
    <rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">
      <channel>
        <atom:link rel="next" href="https://acme.teamtailor.com/jobs.rss?page=2" />
        <item>
          <title>Data Analyst</title>
          <link>https://acme.teamtailor.com/jobs/111-data-analyst</link>
          <guid>tt-111</guid>
        </item>
      </channel>
    </rss>"""
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(url__regex=r"https://acme\.teamtailor\.com/jobs\.rss.*")
        route.mock(return_value=httpx.Response(200, text=rss))
        src = TeamtailorSource(
            "teamtailor:acme",
            {"slug": "acme", "company": "Acme", "max_pages": 10, "rate_limit_rpm": 0},
        )
        try:
            jobs = src.fetch()
        finally:
            src.close()
        assert route.call_count == 2
    assert len(jobs) == 1


def test_recruitee_xml_adapter():
    xml = """<?xml version="1.0" encoding="UTF-8"?>
    <offers>
      <offer>
        <id>55</id>
        <title>Data Quality Analyst</title>
        <description><![CDATA[<p>Check data</p>]]></description>
        <careers_url>https://acme.recruitee.com/o/data-quality-analyst</careers_url>
        <apply_url>https://acme.recruitee.com/o/data-quality-analyst/c/new</apply_url>
        <city>Sydney</city>
        <country>Australia</country>
        <remote>false</remote>
        <employment_type>full_time</employment_type>
        <published_at>2026-12-29 10:00:00</published_at>
      </offer>
    </offers>"""
    with respx.mock(assert_all_called=True) as mock:
        mock.get("https://acme.recruitee.com/api/feeds/offers.xml").mock(
            return_value=httpx.Response(200, text=xml)
        )
        src = RecruiteeSource(
            "recruitee_xml:acme",
            {"slug": "acme", "company": "Acme", "rate_limit_rpm": 0},
        )
        try:
            jobs = src.fetch()
        finally:
            src.close()
    assert len(jobs) == 1
    job = jobs[0]
    assert job.title == "Data Quality Analyst"
    assert job.location == "Sydney, Australia"
    assert job.description_text == "Check data"
    assert job.ats_vendor == "recruitee"
    assert job.ats_job_id == "55"


def test_bamboohr_and_breezy_adapters():
    bamboo_payload = {
        "result": [
            {
                "id": 42,
                "jobOpeningName": "Reporting Officer",
                "location": "Sydney, NSW",
                "employmentStatusLabel": "Full-Time",
                "isRemote": False,
                "postedDate": "2026-12-29",
            }
        ]
    }
    breezy_payload = [
        {
            "id": "abc123def",
            "name": "BI Analyst",
            "location": {"name": "Remote"},
            "description": "<p>Power BI</p>",
            "published_date": "2026-12-30T00:00:00Z",
            "url": "https://acme.breezy.hr/p/abc123def-bi-analyst",
        }
    ]
    with respx.mock(assert_all_called=True) as mock:
        mock.get("https://acme.bamboohr.com/careers/list").mock(
            return_value=httpx.Response(200, json=bamboo_payload)
        )
        mock.get("https://acme.breezy.hr/json").mock(
            return_value=httpx.Response(200, json=breezy_payload)
        )
        bamboo = BambooHRSource(
            "bamboohr:acme",
            {"slug": "acme", "company": "Acme", "rate_limit_rpm": 0},
        )
        breezy = BreezySource(
            "breezy:acme", {"slug": "acme", "company": "Acme", "rate_limit_rpm": 0}
        )
        try:
            bjobs = bamboo.fetch()
            zjobs = breezy.fetch()
        finally:
            bamboo.close()
            breezy.close()
    assert bjobs[0].ats_vendor == "bamboohr"
    assert bjobs[0].title == "Reporting Officer"
    assert zjobs[0].ats_vendor == "breezy"
    assert zjobs[0].description_text == "Power BI"


def test_workable_conditional_request_cached(store):
    store.upsert_source("workable:acme", "workable", tier="slow", config={"slug": "acme"})
    store.update_source_health("workable:acme", ok=True, etag='"v1"')

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("if-none-match") == '"v1"'
        return httpx.Response(304)

    with respx.mock(assert_all_called=True) as mock:
        mock.get(
            "https://apply.workable.com/api/v1/widget/accounts/acme?details=true"
        ).mock(side_effect=handler)
        src = WorkableSource(
            "workable:acme",
            {"slug": "acme", "company": "Acme", "rate_limit_rpm": 0},
            store=store,
        )
        try:
            jobs = src.fetch()
        finally:
            src.close()
    assert jobs == []

    payload = {
        "jobs": [
            {
                "shortcode": "XYZ123",
                "title": "Data Analyst",
                "location": {"city": "Sydney", "region": "NSW", "country": "Australia"},
                "description": "<p>SQL</p>",
                "telecommuting": True,
                "published_on": "2026-12-30",
            }
        ]
    }
    with respx.mock(assert_all_called=True) as mock:
        route = mock.get(
            "https://apply.workable.com/api/v1/widget/accounts/acme?details=true"
        ).mock(
            return_value=httpx.Response(
                200, json=payload, headers={"ETag": '"v2"', "Last-Modified": "Wed, 30 Dec 2026 10:00:00 GMT"}
            )
        )
        src = WorkableSource(
            "workable:acme",
            {"slug": "acme", "company": "Acme", "rate_limit_rpm": 0},
        )
        try:
            jobs = src.fetch()
        finally:
            src.close()
        assert route.called
    assert len(jobs) == 1
    assert jobs[0].ats_vendor == "workable"
    assert jobs[0].remote_mode.value == "remote"


def test_freehire_search_and_changes():
    changes_payload = {
        "data": [
            {
                "public_slug": "fh-changes",
                "title": "Data Ops",
                "company": "Acme",
                "location": "Sydney",
                "url": "https://example.com/jobs/changes",
                "work_mode": "remote",
                "posted_at": "2026-12-30T00:00:00Z",
                "description": "<p>Ops</p>",
                "enrichment": {
                    "salary_min": 60000,
                    "salary_max": 70000,
                    "salary_currency": "AUD",
                    "employment_type": "full_time",
                    "seniority": "junior",
                },
                "skills": ["SQL"],
            }
        ],
        "meta": {"total": 1},
    }
    search_payload = {
        "data": [
            {
                "public_slug": "fh-search",
                "title": "Reporting Analyst",
                "company": "Beta Ltd",
                "company_slug": "beta",
                "location": "Melbourne",
                "url": "https://boards.greenhouse.io/beta/jobs/777?utm_source=freehire",
                "work_mode": "hybrid",
                "posted_at": "2026-12-29T00:00:00Z",
                "description": "<p>Build reports</p>",
                "skills": ["Power BI"],
                "enrichment": {},
            }
        ],
        "meta": {"total": 1},
    }
    with respx.mock(assert_all_called=True) as mock:
        mock.get(url__startswith="https://freehire.dev/api/v1/jobs/changes").mock(
            return_value=httpx.Response(200, json=changes_payload)
        )
        mock.get(url__startswith="https://freehire.dev/api/v1/jobs/search").mock(
            return_value=httpx.Response(200, json=search_payload)
        )
        src = FreehireSource(
            "freehire",
            {
                "base_url": "https://freehire.dev/api/v1",
                "queries": ["data analyst"],
                "countries": ["AU"],
                "include_changes": True,
                "rate_limit_rpm": 0,
            },
        )
        try:
            jobs = src.fetch()
        finally:
            src.close()
    assert {j.external_id for j in jobs} == {"fh-changes", "fh-search"}
    by_id = {j.external_id: j for j in jobs}
    assert by_id["fh-changes"].salary_min == 60000
    assert by_id["fh-changes"].employment_type == "full_time"
    assert by_id["fh-changes"].remote_mode.value == "remote"
    assert by_id["fh-search"].remote_mode.value == "hybrid"
    assert by_id["fh-search"].ats_vendor == "greenhouse"
    assert by_id["fh-search"].ats_slug == "beta"
    assert by_id["fh-search"].ats_job_id == "777"


def test_freehire_real_api_search_paths_and_envelopes():
    data_payload = {
        "data": [
            {
                "public_slug": "fh-data",
                "title": "Data Analyst",
                "company": "Acme",
                "location": "Sydney",
                "url": "https://boards.greenhouse.io/acme/jobs/1",
                "work_mode": "remote",
                "posted_at": "2026-12-30T00:00:00Z",
                "description": "<p>SQL</p>",
                "skills": ["SQL"],
                "enrichment": {},
            }
        ],
        "meta": {"total": 1, "limit": 50, "offset": 0},
    }
    jobs_payload = {
        "jobs": [
            {
                "public_slug": "fh-jobs",
                "title": "BI Analyst",
                "company": "Beta",
                "location": "Melbourne",
                "url": "https://example.com/jobs/bi",
                "work_mode": "hybrid",
                "posted_at": "2026-12-29T00:00:00Z",
                "description": "<p>Power BI</p>",
                "enrichment": {},
            }
        ],
    }
    seen_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        payload = data_payload if len(seen_requests) == 1 else jobs_payload
        return httpx.Response(200, json=payload)

    with respx.mock(assert_all_called=True) as mock:
        route = mock.get(
            url__startswith="https://freehire.dev/api/v1/jobs/search"
        ).mock(side_effect=handler)
        src = FreehireSource(
            "freehire",
            {
                "base_url": "https://freehire.dev/api/v1",
                "queries": ["data analyst", "business intelligence"],
                "countries": ["AU"],
                "include_remote": True,
                "rate_limit_rpm": 0,
            },
        )
        try:
            jobs = src.fetch()
        finally:
            src.close()
        assert route.call_count == 2

    assert {j.external_id for j in jobs} == {"fh-data", "fh-jobs"}
    first = seen_requests[0]
    assert first.url.path == "/api/v1/jobs/search"
    assert first.url.params["q"] == "data analyst"
    assert first.url.params["limit"] == "50"
    assert first.url.params["offset"] == "0"
    assert first.url.params["semantic_ratio"] == "0"
    assert first.url.params.get_list("countries") == ["au"]
    assert "include_remote" not in first.url.params


def test_himalayas_adapter():
    payload = {
        "jobs": [
            {
                "guid": "h-1",
                "title": "Remote Data Analyst",
                "companyName": "RemoteCo",
                "locationRestrictions": ["Worldwide"],
                "pubDate": "2026-12-30T00:00:00Z",
                "description": "<p>SQL and dashboards</p>",
                "applicationLink": "https://boards.greenhouse.io/remoteco/jobs/888",
                "categories": ["SQL", "Analytics"],
            }
        ]
    }
    with respx.mock(assert_all_called=True) as mock:
        mock.get(url__startswith="https://himalayas.app/jobs/api").mock(
            return_value=httpx.Response(200, json=payload)
        )
        src = HimalayasSource(
            "himalayas", {"limit": 50, "rate_limit_rpm": 0}
        )
        try:
            jobs = src.fetch()
        finally:
            src.close()
    assert len(jobs) == 1
    job = jobs[0]
    assert job.company == "RemoteCo"
    assert job.remote_mode.value == "remote"
    assert job.ats_vendor == "greenhouse"
    assert job.ats_slug == "remoteco"


def test_weworkremotely_and_remoteok_and_nodesk():
    rss = """<?xml version="1.0"?>
    <rss version="2.0">
      <channel>
        <item>
          <title>Acme Corp: Data Analyst</title>
          <link>https://weworkremotely.com/remote-jobs/acme-data-analyst</link>
          <guid>wwr-1</guid>
          <pubDate>Wed, 30 Dec 2026 10:00:00 +0000</pubDate>
          <description><![CDATA[<p>Remote role</p>]]></description>
        </item>
      </channel>
    </rss>"""
    remoteok_payload = [
        {"legal": "RemoteOK API notice"},
        {
            "id": "r1",
            "position": "Data Analyst",
            "company": "RemoteCo",
            "location": "Worldwide",
            "description": "<p>SQL</p>",
            "tags": ["SQL", "BI"],
            "epoch": 1767100000,
            "url": "https://remoteok.com/remote-jobs/r1",
            "apply_url": "https://boards.greenhouse.io/remoteco/jobs/9",
        },
    ]
    nodesk_rss = """<?xml version="1.0"?>
    <rss version="2.0">
      <channel>
        <item>
          <title>Junior Data Analyst</title>
          <link>https://nodesk.co/remote-jobs/junior-data-analyst/</link>
          <guid>nd-1</guid>
          <description><![CDATA[<p>Great role</p>]]></description>
        </item>
      </channel>
    </rss>"""
    with respx.mock(assert_all_called=True) as mock:
        mock.get("https://weworkremotely.com/remote-jobs.rss").mock(
            return_value=httpx.Response(200, text=rss)
        )
        mock.get("https://remoteok.com/api").mock(
            return_value=httpx.Response(200, json=remoteok_payload)
        )
        mock.get("https://nodesk.co/remote-jobs/index.xml").mock(
            return_value=httpx.Response(200, text=nodesk_rss)
        )
        wwr = WeWorkRemotelySource(
            "weworkremotely", {"feeds": ["https://weworkremotely.com/remote-jobs.rss"], "rate_limit_rpm": 0}
        )
        rok = RemoteOkSource("remoteok", {"rate_limit_rpm": 0})
        nd = NoDeskSource("nodesk", {"rate_limit_rpm": 0})
        try:
            wjobs = wwr.fetch()
            rjobs = rok.fetch()
            njobs = nd.fetch()
        finally:
            wwr.close()
            rok.close()
            nd.close()
    assert len(wjobs) == 1
    assert wjobs[0].company == "Acme Corp"
    assert wjobs[0].title == "Data Analyst"
    assert "Remote role" in wjobs[0].description_text
    assert len(rjobs) == 1
    assert rjobs[0].company == "RemoteCo"
    assert rjobs[0].ats_vendor == "greenhouse"
    assert rjobs[0].ats_job_id == "9"
    assert len(njobs) == 1
    assert njobs[0].title == "Junior Data Analyst"


def test_imap_alert_email_parsing_seek_linkedin_indeed():
    def make_email(sender: str, subject: str, html: str) -> str:
        return (
            f"From: {sender}\r\n"
            "To: me@example.com\r\n"
            f"Subject: {subject}\r\n"
            "Date: Wed, 30 Dec 2026 10:00:00 +0000\r\n"
            "MIME-Version: 1.0\r\n"
            'Content-Type: text/html; charset="utf-8"\r\n'
            "\r\n"
            f"{html}"
        )

    seek_html = """
    <html><body><table>
      <tr><td>
        <a href="https://www.seek.com.au/job/12345678?type=standard&utm_source=email">Data Analyst</a><br>
        Quantium<br>
        Sydney NSW
      </td></tr>
    </table></body></html>"""
    linkedin_html = """
    <html><body>
      <div class="job-card">
        <a href="https://www.linkedin.com/jobs/view/9876543210/?trackingId=abc">Reporting Analyst</a>
        <div>Culture Amp</div>
        <div>Melbourne VIC</div>
      </div>
    </body></html>"""
    indeed_html = """
    <html><body>
      <div>
        <a href="https://au.indeed.com/viewjob?jk=abc123def&from=email">Insights Officer</a>
        <span>Eucalyptus</span>
        <span>Remote</span>
      </div>
    </body></html>"""

    trusted = ["seek.com.au", "linkedin.com", "indeed.com"]
    seek_jobs = parse_alert_email(
        make_email("SEEK Jobs <alerts@seek.com.au>", "New SEEK jobs", seek_html),
        trusted_senders=trusted,
    )
    li_jobs = parse_alert_email(
        make_email("LinkedIn <jobalerts-noreply@linkedin.com>", "Jobs for you", linkedin_html),
        trusted_senders=trusted,
    )
    indeed_jobs = parse_alert_email(
        make_email("Indeed <alerts@indeed.com>", "New jobs", indeed_html),
        trusted_senders=trusted,
    )
    assert len(seek_jobs) == 1
    sj = seek_jobs[0]
    assert sj.ats_vendor == "seek"
    assert sj.ats_job_id == "12345678"
    assert sj.title == "Data Analyst"
    assert sj.company == "Quantium"
    assert sj.location == "Sydney NSW"
    assert "utm_source" not in sj.url
    assert sj.source_kind == "imap_alerts"

    assert len(li_jobs) == 1
    lj = li_jobs[0]
    assert lj.ats_vendor == "linkedin"
    assert lj.ats_job_id == "9876543210"
    assert lj.title == "Reporting Analyst"
    assert lj.company == "Culture Amp"

    assert len(indeed_jobs) == 1
    ij = indeed_jobs[0]
    assert ij.ats_vendor == "indeed"
    assert ij.ats_job_id == "abc123def"
    assert ij.title == "Insights Officer"
    assert ij.company == "Eucalyptus"

    # Untrusted sender returns nothing.
    assert (
        parse_alert_email(
            make_email("Spammer <x@evil.example>", "Jobs", seek_html),
            trusted_senders=trusted,
        )
        == []
    )


def test_jobspy_degrades_cleanly_if_missing(monkeypatch):
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "jobspy":
            raise ModuleNotFoundError("No module named 'jobspy'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    src = JobSpySource(
        "jobspy",
        {"sites": ["seek"], "queries": ["data analyst"], "rate_limit_rpm": 0},
    )
    try:
        assert src.fetch() == []
    finally:
        src.close()


def test_jobspy_maps_scraped_rows(monkeypatch):
    fake_module = SimpleNamespace(
        scrape_jobs=lambda **kwargs: SimpleNamespace(
            to_dict=lambda orient: [
                {
                    "title": "Data Analyst",
                    "company": "Acme",
                    "location": "Sydney, NSW",
                    "job_url": "https://au.indeed.com/viewjob?jk=jk123",
                    "job_url_direct": "https://boards.greenhouse.io/acme/jobs/11",
                    "description": "<p>SQL</p>",
                    "date_posted": "2026-12-30",
                    "min_amount": 30,
                    "max_amount": 40,
                    "currency": "AUD",
                    "interval": "hourly",
                    "is_remote": True,
                    "site": "indeed",
                    "id": "jk123",
                }
            ]
        )
    )
    monkeypatch.setitem(sys.modules, "jobspy", fake_module)
    src = JobSpySource(
        "jobspy",
        {"sites": ["indeed"], "queries": ["data analyst"], "rate_limit_rpm": 0},
    )
    try:
        jobs = src.fetch()
    finally:
        src.close()
    assert len(jobs) == 1
    assert jobs[0].ats_vendor == "greenhouse"
    assert jobs[0].salary_period == "hourly"
    assert jobs[0].remote_mode.value == "remote"


# ---------------------------------------------------------------------------
# SSRF, rate limiting / Retry-After
# ---------------------------------------------------------------------------


def test_ssrf_validator_blocks_private_and_metadata(monkeypatch):
    for bad in (
        "http://127.0.0.1/job",
        "http://localhost:8000/job",
        "http://10.0.0.5/job",
        "http://192.168.1.1/job",
        "http://172.16.0.1/job",
        "http://169.254.169.254/latest/meta-data",
        "http://[::1]/job",
        "file:///etc/passwd",
        "ftp://example.com/job",
    ):
        with pytest.raises(base.UnsafeUrlError):
            base.validate_url(bad)

    assert base.validate_url("https://example.com/jobs/1")
    assert base.validate_url("http://127.0.0.1/job", allow_local=True)
    assert base.validate_url("http://localhost:8000/job", allow_local=True)

    monkeypatch.setattr(base, "_resolve_host_ips", lambda host: ("10.0.0.7",))
    with pytest.raises(base.UnsafeUrlError):
        base.validate_url("https://internal-looking.example/job")


@pytest.mark.parametrize(
    "target",
    [
        "http://169.254.169.254/latest/meta-data",
        "http://127.0.0.1/secret",
    ],
)
def test_http_fetcher_blocks_redirect_to_private_target(target):
    fetcher = base.HttpFetcher(
        source_id=f"test-ssrf-redirect-{target}",
        rpm=0,
        max_retries=0,
    )
    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://example.com/redirect").mock(
            return_value=httpx.Response(302, headers={"Location": target})
        )
        target_route = mock.get(target).mock(
            return_value=httpx.Response(200, text="internal secret")
        )
        try:
            with pytest.raises(base.UnsafeUrlError):
                fetcher.get("https://example.com/redirect")
        finally:
            fetcher.close()
        assert target_route.call_count == 0
    base.reset_rate_limiters()


def test_transient_dns_failure_not_cached_and_fails_closed(monkeypatch):
    import socket as socket_mod

    calls = {"n": 0}

    def flaky_getaddrinfo(host, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise socket_mod.gaierror("temporary failure in name resolution")
        return [
            (
                socket_mod.AF_INET,
                socket_mod.SOCK_STREAM,
                socket_mod.IPPROTO_TCP,
                "",
                ("93.184.216.34", 0),
            )
        ]

    monkeypatch.setattr(base, "_resolve_host_ips", _REAL_RESOLVE_HOST_IPS)
    monkeypatch.setattr(base, "_dns_cache", {})
    monkeypatch.setattr(base.socket, "getaddrinfo", flaky_getaddrinfo)

    assert base._resolve_host_ips("flaky.example") == ()
    assert "flaky.example" not in base._dns_cache

    monkeypatch.setattr(base, "_resolve_host_ips", lambda host: ())
    with pytest.raises(base.UnsafeUrlError):
        base.validate_url("https://flaky.example/job")
    assert base.validate_url("https://flaky.example/job", allow_private=True) == (
        "https://flaky.example/job"
    )

    monkeypatch.setattr(base, "_resolve_host_ips", _REAL_RESOLVE_HOST_IPS)
    assert base._resolve_host_ips("flaky.example") == ("93.184.216.34",)


@pytest.mark.parametrize(
    "target",
    [
        "http://169.254.169.254/latest/meta-data",
        "http://127.0.0.1/secret",
    ],
)
def test_liveness_blocks_redirect_to_private_target(target):
    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://example.com/jobs/redirect").mock(
            return_value=httpx.Response(302, headers={"Location": target})
        )
        target_route = mock.get(target).mock(
            return_value=httpx.Response(200, text="internal secret")
        )
        status, reason = liveness.check_url_liveness(
            "https://example.com/jobs/redirect"
        )
        assert status == "error"
        assert reason.startswith("blocked_url")
        assert target_route.call_count == 0


def test_liveness_validator_exception_fails_closed(monkeypatch):
    def broken_validate(url, **kwargs):
        raise RuntimeError("validator unavailable")

    monkeypatch.setattr(base, "validate_url", broken_validate)
    status, reason = liveness.check_url_liveness("https://example.com/jobs/active")
    assert status == "error"
    assert "validator_error" in reason


def test_liveness_blocks_redirect_with_injected_client():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "example.com":
            return httpx.Response(
                302, headers={"Location": "http://127.0.0.1/secret"}
            )
        return httpx.Response(200, text="internal secret")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        status, reason = liveness.check_url_liveness(
            "https://example.com/jobs/redirect", client=client
        )
    finally:
        client.close()
    assert status == "error"
    assert reason.startswith("blocked_url")


def test_liveness_metadata_redirect_blocked_even_when_local_allowed():
    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://example.com/jobs/redirect").mock(
            return_value=httpx.Response(
                302,
                headers={"Location": "http://169.254.169.254/latest/meta-data"},
            )
        )
        target_route = mock.get(
            "http://169.254.169.254/latest/meta-data"
        ).mock(return_value=httpx.Response(200, text="internal secret"))
        status, reason = liveness.check_url_liveness(
            "https://example.com/jobs/redirect", allow_local=True
        )
        assert status == "error"
        assert reason.startswith("blocked_url")
        assert target_route.call_count == 0


def test_http_fetcher_respects_retry_after():
    sleeps: list[float] = []
    fetcher = base.HttpFetcher(
        source_id="test-retry",
        rpm=0,
        max_retries=1,
        backoff_base_s=0.5,
        sleep_fn=sleeps.append,
    )
    with respx.mock(assert_all_called=True) as mock:
        route = mock.get("https://example.com/api")
        route.side_effect = [
            httpx.Response(429, headers={"Retry-After": "2"}),
            httpx.Response(200, json={"ok": True}),
        ]
        try:
            resp = fetcher.get("https://example.com/api")
        finally:
            fetcher.close()
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    assert fetcher.http_429_count == 1
    assert 2.0 in sleeps
    base.reset_rate_limiters()


# ---------------------------------------------------------------------------
# Liveness
# ---------------------------------------------------------------------------


def test_liveness_statuses_and_soft_404():
    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://example.com/jobs/active").mock(
            return_value=httpx.Response(200, text="<h1>Data Analyst</h1><p>Apply now</p>")
        )
        mock.get("https://example.com/jobs/404").mock(return_value=httpx.Response(404))
        mock.get("https://example.com/jobs/410").mock(return_value=httpx.Response(410))
        mock.get("https://example.com/jobs/closed").mock(
            return_value=httpx.Response(
                200, text="<html><body>Sorry, this job is no longer available.</body></html>"
            )
        )
        mock.get("https://example.com/jobs/filled").mock(
            return_value=httpx.Response(
                200, text="<html><body>This position has been filled.</body></html>"
            )
        )
        mock.get("https://example.com/jobs/noaccept").mock(
            return_value=httpx.Response(
                200, text="<html><body>We are no longer accepting applications.</body></html>"
            )
        )
        mock.get("https://example.com/jobs/expired").mock(
            return_value=httpx.Response(
                200, text="<html><body>This job has expired.</body></html>"
            )
        )

        assert liveness.check_url_liveness("https://example.com/jobs/active")[0] == "active"
        assert liveness.check_url_liveness("https://example.com/jobs/404")[0] == "404"
        assert liveness.check_url_liveness("https://example.com/jobs/410")[0] == "expired"
        status, reason = liveness.check_url_liveness("https://example.com/jobs/closed")
        assert status == "closed" and reason.startswith("soft_404:")
        assert liveness.check_url_liveness("https://example.com/jobs/filled")[0] == "closed"
        assert liveness.check_url_liveness("https://example.com/jobs/noaccept")[0] == "closed"
        assert liveness.check_url_liveness("https://example.com/jobs/expired")[0] == "expired"


def test_liveness_workday_empty_job_redirect():
    original = (
        "https://acme.wd1.myworkdayjobs.com/en-US/Careers/job/Remote/Data-Analyst_REQ1"
    )
    target = "https://acme.wd1.myworkdayjobs.com/en-US/Careers"
    with respx.mock(assert_all_called=True) as mock:
        mock.get(original).mock(
            return_value=httpx.Response(302, headers={"Location": target})
        )
        mock.get(target).mock(
            return_value=httpx.Response(200, text="<html><body>Careers</body></html>")
        )
        status, reason = liveness.check_url_liveness(original)
    assert status == "closed"
    assert reason == "workday_empty_job_redirect"


def test_check_active_jobs_liveness_expires_closed_job(store):
    job_id, is_new, _ = store.upsert_job_and_sighting(
        canonical_key="url:abc123",
        canonical_url="https://example.com/jobs/closed",
        apply_url="https://example.com/jobs/closed",
        company="Acme",
        company_norm="acme",
        title="Data Analyst",
        title_norm="data analyst",
        location="Sydney",
        remote_mode="unknown",
        employment_type=None,
        seniority=None,
        salary_min=None,
        salary_max=None,
        salary_currency=None,
        salary_period=None,
        posted_at=None,
        deadline_at=None,
        description_md="",
        description_hash="h",
        language="en",
        ats_vendor=None,
        ats_slug=None,
        ats_job_id=None,
        is_direct_employer=True,
        applicant_count=None,
        source_id="test",
        external_key="ext1",
        source_job_id="ext1",
        raw_url="https://example.com/jobs/closed",
    )
    assert is_new
    with respx.mock(assert_all_called=True) as mock:
        mock.get("https://example.com/jobs/closed").mock(
            return_value=httpx.Response(
                200, text="<html><body>This job is no longer available.</body></html>"
            )
        )
        summary = liveness.check_active_jobs_liveness(store)
    assert summary["checked"] == 1
    assert summary["closed"] == 1
    assert summary["updated"] == 1
    job = store.get_job(job_id)
    assert job["pipeline_state"] == "expired"
    with store.read_conn() as conn:
        row = conn.execute(
            "SELECT status FROM sightings WHERE job_id = ?", (job_id,)
        ).fetchone()
    assert row["status"] == "closed"


def _insert_liveness_job(store, url: str = "https://example.com/jobs/closed"):
    job_id, is_new, _ = store.upsert_job_and_sighting(
        canonical_key="url:lease123",
        canonical_url=url,
        apply_url=url,
        company="Acme",
        company_norm="acme",
        title="Data Analyst",
        title_norm="data analyst",
        location="Sydney",
        remote_mode="unknown",
        employment_type=None,
        seniority=None,
        salary_min=None,
        salary_max=None,
        salary_currency=None,
        salary_period=None,
        posted_at=None,
        deadline_at=None,
        description_md="",
        description_hash="h",
        language="en",
        ats_vendor=None,
        ats_slug=None,
        ats_job_id=None,
        is_direct_employer=True,
        applicant_count=None,
        source_id="test",
        external_key="ext-lease",
        source_job_id="ext-lease",
        raw_url=url,
    )
    assert is_new
    return job_id


def test_check_active_jobs_liveness_skips_active_lease(store):
    job_id = _insert_liveness_job(store)
    store.update_job_fields(
        job_id,
        pipeline_state="draft_ready",
        lease_owner="worker-1",
        lease_expires_at="2099-01-01T00:00:00+00:00",
    )
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get("https://example.com/jobs/closed").mock(
            return_value=httpx.Response(404)
        )
        summary = liveness.check_active_jobs_liveness(store)
        assert route.call_count == 0
    assert summary["checked"] == 0
    job = store.get_job(job_id)
    assert job["pipeline_state"] == "draft_ready"
    assert job["lease_owner"] == "worker-1"


def test_check_active_jobs_liveness_does_not_expire_newly_leased_job(
    store, monkeypatch
):
    job_id = _insert_liveness_job(store)
    store.update_job_fields(job_id, pipeline_state="t1_pending")

    def lease_then_closed(url, **kwargs):
        store.update_job_fields(
            job_id,
            lease_owner="worker-2",
            lease_expires_at="2099-01-01T00:00:00+00:00",
        )
        return "closed", "soft_404:job_no_longer_available"

    monkeypatch.setattr(liveness, "check_url_liveness", lease_then_closed)
    summary = liveness.check_active_jobs_liveness(store)
    assert summary["checked"] == 1
    assert summary["updated"] == 0
    job = store.get_job(job_id)
    assert job["pipeline_state"] == "t1_pending"
    assert job["lease_owner"] == "worker-2"
    with store.read_conn() as conn:
        row = conn.execute(
            "SELECT status FROM sightings WHERE job_id = ?", (job_id,)
        ).fetchone()
    assert row["status"] == "active"


# ---------------------------------------------------------------------------
# Runner and end-to-end
# ---------------------------------------------------------------------------


def _make_cfg(sources: dict) -> SimpleNamespace:
    return SimpleNamespace(
        sources=sources,
        load_profile=lambda: None,
    )


def test_run_scan_end_to_end_repost_and_tier0(store, capsys):
    gh_payload = {
        "jobs": [
            {
                "id": 101,
                "title": "Data Analyst",
                "absolute_url": "https://boards.greenhouse.io/quantium/jobs/101",
                "location": {"name": "Sydney, NSW"},
                "content": "<p>Analyse commercial data</p>",
                "first_published": "2026-12-30T10:00:00Z",
            }
        ]
    }
    freehire_search = {
        "data": [
            {
                "public_slug": "fh-repost",
                "title": "Data Analyst",
                "company": "Quantium Pty Ltd",
                "location": "Sydney",
                "url": "https://example.com/external/data-analyst",
                "description": "<p>Another posting</p>",
                "posted_at": "2026-12-30T12:00:00Z",
            },
            {
                "public_slug": "fh-scam",
                "title": "Unpaid Scam Role",
                "company": "Bad Co",
                "location": "Remote",
                "url": "https://example.com/external/scam",
                "description": "<p>No pay</p>",
                "posted_at": "2026-12-30T12:00:00Z",
            },
        ],
        "meta": {"total": 2},
    }
    sources_cfg = {
        "defaults": {
            "request_timeout_s": 5,
            "max_retries": 0,
            "repost_window_days": 90,
            "circuit_failure_threshold": 3,
            "circuit_cooldown_minutes": 60,
        },
        "greenhouse": {
            "enabled": True,
            "tier": "fast",
            "rate_limit_rpm": 0,
            "boards": [{"slug": "quantium", "company": "Quantium"}],
        },
        "freehire": {
            "enabled": True,
            "tier": "fast",
            "base_url": "https://freehire.dev/api/v1",
            "queries": ["data analyst"],
            "countries": ["AU"],
            "rate_limit_rpm": 0,
        },
    }
    cfg = _make_cfg(sources_cfg)
    calls: list[str] = []

    def fake_t0(job):
        calls.append(job["title"])
        if "scam" in job["title"].lower():
            return {
                "passed": False,
                "reject_reasons": ["unpaid"],
                "scam_risk": 95,
                "ghost_risk": 40,
                "freshness_score": 80,
                "priority_band": "P1",
                "role_lane": RoleLane.UNCLASSIFIED,
                "submission_tier": SubmissionTier.TIER3_HUMAN_PACK,
                "legitimacy_tier": LegitimacyTier.SCAM_BLOCKED,
            }
        return Tier0Result(
            passed=True,
            role_lane=RoleLane.REMOTE_DATA_OPS_BI,
            submission_tier=SubmissionTier.TIER2_ATS_PREFILL,
            priority_band="P1",
            scam_risk=5,
            ghost_risk=10,
            freshness_score=95,
            legitimacy_tier=LegitimacyTier.VERIFIED,
        )

    with respx.mock(assert_all_called=True) as mock:
        mock.get(
            "https://boards-api.greenhouse.io/v1/boards/quantium/jobs?content=true"
        ).mock(return_value=httpx.Response(200, json=gh_payload))
        mock.get(url__startswith="https://freehire.dev/api/v1/jobs/search").mock(
            return_value=httpx.Response(200, json=freehire_search)
        )
        summary = run_scan(cfg, store, t0_evaluator=fake_t0)

    captured = capsys.readouterr()
    assert captured.out == ""

    assert summary["new"] == 2
    assert summary["fetched"] == 3
    assert summary["reposts"] == 1
    assert summary["rejected_t0"] == 1
    assert summary["sources_ok"] == 2
    assert summary["sources_failed"] == 0
    assert len(calls) == 2

    with store.read_conn() as conn:
        jobs = [dict(r) for r in conn.execute("SELECT * FROM jobs ORDER BY id").fetchall()]
        runs = [dict(r) for r in conn.execute("SELECT * FROM source_runs").fetchall()]
        sightings = [dict(r) for r in conn.execute("SELECT * FROM sightings").fetchall()]
    assert len(jobs) == 2
    by_title = {j["title"]: j for j in jobs}
    good = by_title["Data Analyst"]
    assert good["pipeline_state"] == "t1_pending"
    assert good["role_lane"] == "remote_data_ops_bi"
    assert good["submission_tier"] == "tier2_ats_prefill"
    assert good["priority_band"] == "P1"
    assert good["scam_risk"] == 5
    assert good["ghost_risk"] == 10
    assert good["freshness_score"] == 95
    assert good["legitimacy_tier"] == "verified"
    assert json.loads(good["t0_flags_json"])["passed"] is True
    # Repost updated the same job rather than creating a second row.
    assert good["repost_count"] == 1
    # Two sources sighted the same canonical job.
    good_sightings = [s for s in sightings if s["job_id"] == good["id"]]
    assert len(good_sightings) == 2

    bad = by_title["Unpaid Scam Role"]
    assert bad["pipeline_state"] == "t0_rejected"
    assert bad["scam_risk"] == 95
    assert bad["legitimacy_tier"] == "scam_blocked"
    assert json.loads(bad["t0_flags_json"])["reject_reasons"] == ["unpaid"]

    assert {r["source_id"] for r in runs} == {"greenhouse:quantium", "freehire"}
    gh_run = next(r for r in runs if r["source_id"] == "greenhouse:quantium")
    assert gh_run["ok"] == 1
    assert gh_run["fetched_count"] == 1
    assert gh_run["new_count"] == 1
    fh_run = next(r for r in runs if r["source_id"] == "freehire")
    assert fh_run["ok"] == 1
    assert fh_run["fetched_count"] == 2
    assert fh_run["new_count"] == 1
    assert fh_run["repost_count"] == 1
    assert fh_run["rejected_t0_count"] == 1

    assert store.get_source("greenhouse:quantium")["circuit_state"] == "closed"


def test_run_scan_fuzzy_duplicate_merges_sighting(store):
    cfg = _make_cfg(
        {
            "greenhouse": {
                "enabled": True,
                "tier": "fast",
                "rate_limit_rpm": 0,
                "boards": [{"slug": "quantium", "company": "Quantium"}],
            },
            "freehire": {
                "enabled": True,
                "tier": "fast",
                "base_url": "https://freehire.dev/api/v1",
                "queries": ["data analyst"],
                "rate_limit_rpm": 0,
            },
        }
    )
    gh_payload = {
        "jobs": [
            {
                "id": 301,
                "title": "Data Analyst",
                "absolute_url": "https://boards.greenhouse.io/quantium/jobs/301",
                "location": {"name": "Sydney"},
                "content": "<p>Analyse data</p>",
            }
        ]
    }
    fh_payload = {
        "data": [
            {
                "public_slug": "fh-fuzzy",
                "title": "Data Analyst (Remote)",
                "company": "Quantium Pty Ltd",
                "location": "Sydney",
                "url": "https://example.com/jobs/fuzzy",
                "description": "<p>Analyse data</p>",
            }
        ],
        "meta": {"total": 1},
    }
    with respx.mock(assert_all_called=True) as mock:
        mock.get(
            "https://boards-api.greenhouse.io/v1/boards/quantium/jobs?content=true"
        ).mock(return_value=httpx.Response(200, json=gh_payload))
        mock.get(url__startswith="https://freehire.dev/api/v1/jobs/search").mock(
            return_value=httpx.Response(200, json=fh_payload)
        )
        summary = run_scan(cfg, store)
    assert summary["new"] == 1
    assert summary["reposts"] == 1
    jobs = store.list_jobs(limit=10)
    assert len(jobs) == 1
    assert jobs[0]["repost_count"] == 1
    with store.read_conn() as conn:
        sightings = conn.execute("SELECT * FROM sightings").fetchall()
        confidence = conn.execute(
            "SELECT dedupe_confidence FROM sightings WHERE source_id = 'freehire'"
        ).fetchone()
    assert len(sightings) == 2
    assert confidence["dedupe_confidence"] < 1.0


def test_run_scan_repost_never_resets_first_seen_at(store):
    sources_cfg = {
        "greenhouse": {
            "enabled": True,
            "tier": "fast",
            "rate_limit_rpm": 0,
            "boards": [{"slug": "quantium", "company": "Quantium"}],
        }
    }
    cfg = _make_cfg(sources_cfg)
    first_payload = {
        "jobs": [
            {
                "id": 1,
                "title": "Data Analyst",
                "absolute_url": "https://boards.greenhouse.io/quantium/jobs/1",
                "location": {"name": "Sydney"},
                "content": "<p>v1</p>",
            }
        ]
    }
    second_payload = {
        "jobs": [
            {
                "id": 2,
                "title": "Data Analyst",
                "absolute_url": "https://boards.greenhouse.io/quantium/jobs/2",
                "location": {"name": "Sydney"},
                "content": "<p>v2</p>",
            }
        ]
    }
    with respx.mock(assert_all_called=True) as mock:
        route = mock.get(
            "https://boards-api.greenhouse.io/v1/boards/quantium/jobs?content=true"
        )
        route.side_effect = [
            httpx.Response(200, json=first_payload),
            httpx.Response(200, json=second_payload),
        ]
        run_scan(cfg, store)
        first_job = store.list_jobs(limit=1)[0]
        first_seen = first_job["first_seen_at"]
        # Backdate first_seen_at slightly to prove repost does not reset it.
        store.update_job_fields(first_job["id"], first_seen_at=first_seen)
        with store.write_tx() as conn:
            conn.execute(
                "UPDATE jobs SET first_seen_at = ? WHERE id = ?",
                ("2026-12-01T00:00:00+00:00", first_job["id"]),
            )
        summary2 = run_scan(cfg, store)
    assert summary2["reposts"] == 1
    assert summary2["new"] == 0
    jobs = store.list_jobs(limit=10)
    assert len(jobs) == 1
    assert jobs[0]["first_seen_at"] == "2026-12-01T00:00:00+00:00"
    assert jobs[0]["repost_count"] == 1


def test_run_scan_unavailable_t0_evaluator_fails_closed(store, monkeypatch):
    import jobsearch.ingest.runner as runner_mod

    monkeypatch.setattr(runner_mod, "_resolve_t0_evaluator", lambda _: None)
    payload = {
        "jobs": [
            {
                "id": 7,
                "title": "BI Analyst",
                "absolute_url": "https://boards.greenhouse.io/quantium/jobs/7",
                "location": {"name": "Remote"},
                "content": "<p>Power BI</p>",
            }
        ]
    }
    cfg = _make_cfg(
        {
            "greenhouse": {
                "enabled": True,
                "tier": "fast",
                "rate_limit_rpm": 0,
                "boards": [{"slug": "quantium", "company": "Quantium"}],
            }
        }
    )
    with respx.mock(assert_all_called=True) as mock:
        mock.get(
            "https://boards-api.greenhouse.io/v1/boards/quantium/jobs?content=true"
        ).mock(return_value=httpx.Response(200, json=payload))
        summary = run_scan(cfg, store)
    assert summary["new"] == 1
    job = store.list_jobs(limit=1)[0]
    assert job["pipeline_state"] == "error"
    assert job["pipeline_state"] != "t1_pending"
    flags = json.loads(job["t0_flags_json"])
    assert flags["passed"] is False
    assert "error" in flags


def test_run_scan_raising_t0_evaluator_fails_closed(store):
    payload = {
        "jobs": [
            {
                "id": 9,
                "title": "Data Analyst",
                "absolute_url": "https://boards.greenhouse.io/quantium/jobs/9",
                "location": {"name": "Sydney"},
                "content": "<p>SQL</p>",
            }
        ]
    }
    cfg = _make_cfg(
        {
            "greenhouse": {
                "enabled": True,
                "tier": "fast",
                "rate_limit_rpm": 0,
                "boards": [{"slug": "quantium", "company": "Quantium"}],
            }
        }
    )

    def broken_t0(raw):
        raise RuntimeError("tier0 exploded")

    with respx.mock(assert_all_called=True) as mock:
        mock.get(
            "https://boards-api.greenhouse.io/v1/boards/quantium/jobs?content=true"
        ).mock(return_value=httpx.Response(200, json=payload))
        summary = run_scan(cfg, store, t0_evaluator=broken_t0)
    assert summary["new"] == 1
    job = store.list_jobs(limit=1)[0]
    assert job["pipeline_state"] == "error"
    assert job["pipeline_state"] != "t1_pending"
    flags = json.loads(job["t0_flags_json"])
    assert flags["passed"] is False
    assert "tier0 exploded" in flags["error"]


def test_run_scan_injects_first_seen_at_for_undated_job(store):
    payload = {
        "jobs": [
            {
                "id": 10,
                "title": "Data Analyst",
                "absolute_url": "https://boards.greenhouse.io/quantium/jobs/10",
                "location": {"name": "Sydney"},
                "content": "<p>SQL</p>",
                # Deliberately no posting date.
            }
        ]
    }
    cfg = _make_cfg(
        {
            "greenhouse": {
                "enabled": True,
                "tier": "fast",
                "rate_limit_rpm": 0,
                "boards": [{"slug": "quantium", "company": "Quantium"}],
            }
        }
    )
    seen_payloads: list[dict] = []

    def capture_t0(raw):
        seen_payloads.append(dict(raw.raw_payload))
        return Tier0Result(passed=True, priority_band="P0", freshness_score=100)

    with respx.mock(assert_all_called=True) as mock:
        mock.get(
            "https://boards-api.greenhouse.io/v1/boards/quantium/jobs?content=true"
        ).mock(return_value=httpx.Response(200, json=payload))
        run_scan(cfg, store, t0_evaluator=capture_t0)

    job = store.list_jobs(limit=1)[0]
    assert job["posted_at"] is None
    assert seen_payloads
    injected = seen_payloads[0].get("first_seen_at")
    assert injected
    assert injected == job["first_seen_at"]


def test_run_scan_dry_run_no_writes(store):
    payload = {
        "jobs": [
            {
                "id": 8,
                "title": "Data Analyst",
                "absolute_url": "https://boards.greenhouse.io/quantium/jobs/8",
                "location": {"name": "Sydney"},
                "content": "<p>SQL</p>",
            }
        ]
    }
    cfg = _make_cfg(
        {
            "greenhouse": {
                "enabled": True,
                "tier": "fast",
                "rate_limit_rpm": 0,
                "boards": [{"slug": "quantium", "company": "Quantium"}],
            }
        }
    )
    with respx.mock(assert_all_called=True) as mock:
        mock.get(
            "https://boards-api.greenhouse.io/v1/boards/quantium/jobs?content=true"
        ).mock(return_value=httpx.Response(200, json=payload))
        summary = run_scan(cfg, store, dry_run=True)
    assert summary["dry_run"] is True
    assert summary["fetched"] == 1
    assert summary["new"] == 1
    assert store.list_jobs(limit=10) == []
    assert store.get_source("greenhouse:quantium") is None


def test_circuit_breaker_trips_and_skips_source(store):
    cfg = _make_cfg(
        {
            "defaults": {
                "max_retries": 0,
                "circuit_failure_threshold": 2,
                "circuit_cooldown_minutes": 60,
            },
            "greenhouse": {
                "enabled": True,
                "tier": "fast",
                "rate_limit_rpm": 0,
                "max_retries": 0,
                "boards": [{"slug": "quantium", "company": "Quantium"}],
            },
        }
    )
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(
            "https://boards-api.greenhouse.io/v1/boards/quantium/jobs?content=true"
        )
        route.mock(return_value=httpx.Response(500, text="boom"))
        r1 = run_scan(cfg, store)
        r2 = run_scan(cfg, store)
        r3 = run_scan(cfg, store)
        assert route.call_count == 2
    assert r1["sources_failed"] == 1
    assert r2["sources_failed"] == 1
    source = store.get_source("greenhouse:quantium")
    assert source["circuit_state"] == "open"
    assert source["consecutive_failures"] == 2
    assert source["open_until"] is not None
    assert r3["sources_skipped"] == 1
    assert r3["skipped_circuit_open"] == 1
    assert route.call_count == 2


# ---------------------------------------------------------------------------
# Zero-token discovery expansion: Getro VC, AU/research feeds, config sanity
# ---------------------------------------------------------------------------


def test_getro_vc_source_build_id_keyword_search_detail_and_location_filter():
    homepage = (
        '<html><head><script id="__NEXT_DATA__" type="application/json">'
        '{"buildId":"BUILD_ABC","props":{"pageProps":{"initialState":{}}}}'
        "</script></head><body></body></html>"
    )
    jobs_payload = {
        "pageProps": {
            "initialState": {
                "jobs": {
                    "found": [
                        {
                            "id": 101,
                            "title": "Data Analyst",
                            "organization": {"name": "Acme AU", "slug": "acme-au"},
                            "locations": ["Sydney, Australia"],
                            "workMode": "hybrid",
                            "createdAt": 1767100000,
                            "slug": "101-data-analyst",
                            "url": "https://jobs.ashbyhq.com/acmeau/11111111-2222-3333-4444-555555555555",
                            "skills": ["SQL"],
                        },
                        {
                            "id": 102,
                            "title": "Data Engineer",
                            "organization": {"name": "London Co", "slug": "london-co"},
                            "locations": ["London, UK"],
                            "workMode": "on_site",
                            "createdAt": 1767100000,
                            "slug": "102-data-engineer",
                            "url": "https://example.com/jobs/102",
                        },
                    ],
                    "total": 2,
                }
            }
        }
    }
    detail_payload = {
        "pageProps": {
            "initialState": {
                "jobs": {
                    "currentJob": {
                        "id": 101,
                        "title": "Data Analyst",
                        "slug": "101-data-analyst",
                        "organization": {"name": "Acme AU", "slug": "acme-au"},
                        "locations": [{"name": "Sydney, Australia"}],
                        "workMode": "hybrid",
                        "url": "https://jobs.ashbyhq.com/acmeau/11111111-2222-3333-4444-555555555555",
                        "description": "<h2>About</h2><p>Analyse data and build dashboards</p>",
                        "postedAt": "2026-12-29T10:00:00Z",
                        "employmentTypes": ["full_time"],
                        "skills": ["SQL", "Python"],
                    }
                }
            }
        }
    }
    with respx.mock(assert_all_called=True) as mock:
        home_route = mock.get("https://jobs.airtree.vc/jobs").mock(
            return_value=httpx.Response(200, text=homepage)
        )
        data_route = mock.get(
            "https://jobs.airtree.vc/_next/data/BUILD_ABC/jobs.json?q=data"
        ).mock(return_value=httpx.Response(200, json=jobs_payload))
        detail_route = mock.get(
            "https://jobs.airtree.vc/_next/data/BUILD_ABC/companies/"
            "acme-au/jobs/101-data-analyst.json"
        ).mock(return_value=httpx.Response(200, json=detail_payload))
        src = GetroVcSource(
            "getro_vc:airtree",
            {
                "board_url": "https://jobs.airtree.vc/jobs",
                "company": "AirTree Ventures",
                "keywords": ["data"],
                "fetch_details": True,
                "rate_limit_rpm": 0,
            },
        )
        try:
            jobs = src.fetch()
        finally:
            src.close()
        assert home_route.call_count == 1
        assert data_route.call_count == 1
        assert detail_route.call_count == 1

    assert len(jobs) == 1
    job = jobs[0]
    assert job.external_id == "101"
    assert job.title == "Data Analyst"
    assert job.company == "Acme AU"
    assert job.location == "Sydney, Australia"
    assert job.remote_mode.value == "hybrid"
    assert job.url == "https://jobs.airtree.vc/companies/acme-au/jobs/101-data-analyst"
    assert job.apply_url == (
        "https://jobs.ashbyhq.com/acmeau/11111111-2222-3333-4444-555555555555"
    )
    assert "Analyse data and build dashboards" in job.description_text
    assert job.posted_at is not None
    assert job.employment_type == "full_time"
    assert job.skills == ["SQL", "Python"]
    assert job.ats_vendor == "ashby"
    assert job.ats_slug == "acmeau"
    assert job.ats_job_id == "11111111-2222-3333-4444-555555555555"


def test_iworkforsa_cookie_warmup_headers_and_title_filter():
    payload = {
        "total": 2,
        "jobs": [
            {
                "advert_id": 369999,
                "title": "Senior Data Analyst",
                "agency": "Department of Treasury and Finance",
                "classification": ["ASO6 - Administrative Services Officer"],
                "locations": ["Adelaide, SA"],
                "posted_at": "2026-12-29",
                "closes_at": "2027-01-15T18:00:00",
            },
            {
                "advert_id": 370000,
                "title": "Registered Nurse",
                "agency": "SA Health",
                "classification": ["RN-2"],
                "locations": ["Mount Gambier"],
                "posted_at": "2026-12-28",
                "closes_at": "2027-01-10T18:00:00",
            },
        ],
    }
    seen_headers: dict[str, str | None] = {}

    def api_handler(request: httpx.Request) -> httpx.Response:
        seen_headers["modern"] = request.headers.get("x-iwfsa-modern")
        seen_headers["referer"] = request.headers.get("referer")
        seen_headers["cookie"] = request.headers.get("cookie")
        return httpx.Response(200, json=payload)

    with respx.mock(assert_all_called=True) as mock:
        mock.get("https://www.iworkfor.sa.gov.au/page.php?pageID=842").mock(
            return_value=httpx.Response(
                200,
                text="<html>warmup</html>",
                headers={"Set-Cookie": "NRJobBoardID=testcookie123; Path=/"},
            )
        )
        mock.get("https://www.iworkfor.sa.gov.au/iworkforsa/api/jobs.php").mock(
            side_effect=api_handler
        )
        src = IWorkForSaSource(
            "au_research_gov:iworkforsa",
            {
                "base_url": "https://www.iworkfor.sa.gov.au",
                "warmup_url": "https://www.iworkfor.sa.gov.au/page.php?pageID=842",
                "api_url": "https://www.iworkfor.sa.gov.au/iworkforsa/api/jobs.php",
                "rate_limit_rpm": 0,
            },
        )
        try:
            jobs = src.fetch()
        finally:
            src.close()

    assert seen_headers["modern"] == "1"
    assert seen_headers["referer"] == "https://www.iworkfor.sa.gov.au/page.php?pageID=842"
    assert "NRJobBoardID=testcookie123" in (seen_headers["cookie"] or "")
    assert len(jobs) == 1
    job = jobs[0]
    assert job.external_id == "369999"
    assert job.title == "Senior Data Analyst"
    assert job.company == "Department of Treasury and Finance"
    assert job.location == "Adelaide, SA"
    assert "AdvertID=369999" in job.url
    assert job.posted_at is not None
    assert job.deadline_at is not None
    assert job.ats_vendor == "iworkforsa"
    assert job.ats_job_id == "369999"


def test_ea_opportunities_filters_remote_australia_and_job_types():
    payload = [
        {
            "id": "rec1",
            "title": "Research Assistant",
            "organizations": [{"name": "Econ Lab"}],
            "location": "Remote",
            "officeCountries": [],
            "opportunityTypes": ["Full-time"],
            "applicationLink": "https://boards.greenhouse.io/econlab/jobs/55",
            "description": "<p>Applied economics research</p>",
            "createdAt": "2026-12-29T10:00:00.000Z",
            "skillSet": ["Research", "Economics"],
        },
        {
            "id": "rec2",
            "title": "Data Intern",
            "organizations": [{"name": "Policy Org"}],
            "location": "Sydney, Australia",
            "officeCountries": ["Australia"],
            "opportunityTypes": ["Internship"],
            "applicationLink": "https://example.com/jobs/2",
        },
        {
            "id": "rec3",
            "title": "Data Analyst",
            "organizations": [{"name": "UK Org"}],
            "location": "London, UK",
            "officeCountries": ["UK"],
            "opportunityTypes": ["Full-time"],
            "applicationLink": "https://example.com/jobs/3",
        },
        {
            "id": "rec4",
            "title": "AI Course",
            "organizations": [{"name": "Course Org"}],
            "location": "Remote",
            "officeCountries": ["Worldwide"],
            "opportunityTypes": ["Course"],
            "applicationLink": "https://example.com/jobs/4",
        },
    ]
    with respx.mock(assert_all_called=True) as mock:
        mock.get("https://www.effectivealtruism.org/api/opportunities").mock(
            return_value=httpx.Response(200, json=payload)
        )
        src = EaOpportunitiesSource(
            "au_research_gov:ea_opportunities",
            {"url": "https://www.effectivealtruism.org/api/opportunities", "rate_limit_rpm": 0},
        )
        try:
            jobs = src.fetch()
        finally:
            src.close()

    assert {j.external_id for j in jobs} == {"rec1", "rec2"}
    by_id = {j.external_id: j for j in jobs}
    remote_job = by_id["rec1"]
    assert remote_job.company == "Econ Lab"
    assert remote_job.remote_mode.value == "remote"
    assert remote_job.employment_type == "Full-time"
    assert remote_job.ats_vendor == "greenhouse"
    assert remote_job.ats_slug == "econlab"
    assert remote_job.ats_job_id == "55"
    assert "Applied economics research" in remote_job.description_text
    assert "Economics" in remote_job.skills
    assert remote_job.posted_at is not None


def test_80k_hours_algolia_query_and_location_filter():
    seen_bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_bodies.append(json.loads(request.content.decode("utf-8")))
        assert request.headers.get("x-algolia-application-id") == "W6KM1UDIB3"
        assert request.headers.get("x-algolia-api-key") == "test-key"
        return httpx.Response(
            200,
            json={
                "hits": [
                    {
                        "objectID": "22191",
                        "title": "Research Assistant",
                        "company_name": "Longrun",
                        "tags_location_80k": ["Remote, Global", "Global"],
                        "tags_country": ["Remote, Global"],
                        "tags_location_type": ["Remote"],
                        "url_external": "https://longrun.com/careers/1?utm_source=80000hours",
                        "description_short": "<ul><li>Economic research support</li></ul>",
                        "posted_at": 1767100000,
                        "tags_skill": ["Research", "Economics"],
                    },
                    {
                        "objectID": "22222",
                        "title": "Research Assistant",
                        "company_name": "UK Org",
                        "tags_location_80k": ["London, UK", "UK"],
                        "tags_country": ["UK"],
                        "tags_location_type": [],
                        "url_external": "https://example.com/jobs/uk",
                    },
                ]
            },
        )

    with respx.mock(assert_all_called=True) as mock:
        mock.post(
            "https://W6KM1UDIB3-dsn.algolia.net/1/indexes/jobs_prod/query"
        ).mock(side_effect=handler)
        src = EightyKHoursSource(
            "au_research_gov:eightyk_hours",
            {
                "app_id": "W6KM1UDIB3",
                "api_key": "test-key",
                "index": "jobs_prod",
                "queries": ["research assistant"],
                "rate_limit_rpm": 0,
            },
        )
        try:
            jobs = src.fetch()
        finally:
            src.close()

    assert seen_bodies == [{"query": "research assistant", "hitsPerPage": 50}]
    assert len(jobs) == 1
    job = jobs[0]
    assert job.external_id == "22191"
    assert job.title == "Research Assistant"
    assert job.company == "Longrun"
    assert job.remote_mode.value == "remote"
    assert "Economic research support" in job.description_text
    assert job.posted_at is not None
    assert "Economics" in job.skills


def test_predoc_html_parsing():
    html = """
    <html><body>
      <div class="copy">
        <h2><a href="https://example.com/apply/predoc-econ">Predoctoral Research Assistant</a></h2>
        <div class="swiss-text">
          <p><strong>Sponsoring Researchers: </strong>Amanda Kowalski<br/>
          <strong>Sponsoring Institution: </strong>University of Michigan<br/>
          <strong>Fields of Research: </strong>Health Economics and Applied Econometrics<br/>
          <strong>Deadline: </strong>February 28, 2027</p>
          <a class="icon" href="https://example.com/apply/predoc-econ"><span class="sr-only">Predoctoral Research Assistant</span></a>
        </div>
      </div>
      <div class="copy">
        <h2><a href="https://example.com/apply/marketing">Marketing Manager</a></h2>
        <div class="swiss-text">
          <p><strong>Sponsoring Institution: </strong>Acme Corp<br/>
          <strong>Fields of Research: </strong>Marketing</p>
        </div>
      </div>
    </body></html>
    """
    with respx.mock(assert_all_called=True) as mock:
        mock.get("https://www.predoc.org/opportunities").mock(
            return_value=httpx.Response(200, text=html)
        )
        src = PredocSource(
            "au_research_gov:predoc",
            {
                "url": "https://www.predoc.org/opportunities",
                "rate_limit_rpm": 0,
            },
        )
        try:
            jobs = src.fetch()
        finally:
            src.close()

    assert len(jobs) == 1
    job = jobs[0]
    assert job.title == "Predoctoral Research Assistant"
    assert job.company == "University of Michigan"
    assert job.apply_url == "https://example.com/apply/predoc-econ"
    assert "Health Economics and Applied Econometrics" in job.description_text
    assert job.deadline_at is not None
    assert job.deadline_at.isoformat().startswith("2027-02-28")


def test_fri_careers_html_parsing_with_details():
    listing_html = """
    <html><body>
      <div class="list">
        <div class="item">
          <a href="/careers/research-assistant"></a>
          <div class="title">Part-Time Research Assistant</div>
          <ul class="tags"><li>Part Time</li><li>Remote</li></ul>
          <div class="apply">Apply</div>
        </div>
        <div class="item">
          <a href="/careers/student-research-assistant"></a>
          <div class="title">Part-Time Student Research Assistant</div>
          <ul class="tags"><li>Part Time</li><li>Remote</li></ul>
          <div class="apply">Apply</div>
        </div>
      </div>
    </body></html>
    """
    detail_html = (
        '<html><body><h1>Part-Time Research Assistant</h1>'
        '<div class="content"><h4>the role</h4>'
        "<p>Analyze data and aggregate forecasts.</p></div></body></html>"
    )
    with respx.mock(assert_all_called=True) as mock:
        mock.get("https://forecastingresearch.org/careers").mock(
            return_value=httpx.Response(200, text=listing_html)
        )
        mock.get("https://forecastingresearch.org/careers/research-assistant").mock(
            return_value=httpx.Response(200, text=detail_html)
        )
        mock.get("https://forecastingresearch.org/careers/student-research-assistant").mock(
            return_value=httpx.Response(200, text=detail_html)
        )
        src = FriCareersSource(
            "au_research_gov:fri_careers",
            {
                "url": "https://forecastingresearch.org/careers",
                "fetch_details": True,
                "rate_limit_rpm": 0,
            },
        )
        try:
            jobs = src.fetch()
        finally:
            src.close()

    assert {j.title for j in jobs} == {
        "Part-Time Research Assistant",
        "Part-Time Student Research Assistant",
    }
    job = next(j for j in jobs if j.title == "Part-Time Research Assistant")
    assert job.company == "Forecasting Research Institute"
    assert job.location == "Remote"
    assert job.remote_mode.value == "remote"
    assert job.employment_type == "Part Time"
    assert "Analyze data and aggregate forecasts." in job.description_text
    assert job.url == "https://forecastingresearch.org/careers/research-assistant"


def test_micro1_optional_source_filter_and_salary():
    payload = {
        "total": 2,
        "data": [
            {
                "job_id": "job-1",
                "job_name": "Data Science Specialist",
                "company_name": "micro1",
                "domain_slug": "data-science",
                "skills": ["Python", "SQL"],
                "ideal_hourly_rate": {"min": 150, "max": 300},
                "date_posted": "2026-12-30 22:00:00",
                "apply_url": "https://jobs.micro1.ai/post/job-1",
            },
            {
                "job_id": "job-2",
                "job_name": "Graphic Designer",
                "company_name": "micro1",
                "domain_slug": "design",
                "skills": ["Figma", "Illustration"],
                "date_posted": "2026-12-30 22:00:00",
                "apply_url": "https://jobs.micro1.ai/post/job-2",
            },
        ],
    }
    seen_bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_bodies.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json=payload)

    with respx.mock(assert_all_called=True) as mock:
        mock.post(url__startswith="https://prod-api.micro1.ai/api/v1/job/portal").mock(
            side_effect=handler
        )
        src = Micro1Source(
            "micro1",
            {"limit": 100, "max_pages": 1, "rate_limit_rpm": 0},
        )
        try:
            jobs = src.fetch()
        finally:
            src.close()

    assert seen_bodies[0]["action"] == "get_all_jobs"
    assert seen_bodies[0]["filters"] == {"type": ["EXPERT"]}
    assert len(jobs) == 1
    job = jobs[0]
    assert job.external_id == "job-1"
    assert job.title == "Data Science Specialist"
    assert job.salary_min == 150
    assert job.salary_max == 300
    assert job.salary_period == "hourly"
    assert job.salary_currency == "USD"


def test_sources_yaml_live_verified_config_and_specs():
    cfg_path = Path(__file__).resolve().parents[1] / "config" / "sources.yaml"
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    assert isinstance(cfg, dict)

    gh_slugs = {b["slug"] for b in cfg["greenhouse"]["boards"]}
    assert gh_slugs == {
        "quantium",
        "cultureamp",
        "eucalyptus",
        "nousgroup",
        "nearmap",
        "whogivesacrap",
        "block",
        "stripe",
        "gitlab",
        "canonical",
        "cloudflare",
        "elastic",
        "mongodb",
        "agoda",
        "coupang",
        "xendit",
        "groww",
        "twilio",
        "airbnb",
    }
    assert "remote" not in gh_slugs  # poison: General Assembly Remote Jobs
    assert "wise" not in gh_slugs  # poison: Wise Worksite Field Sales

    ashby_slugs = {b["slug"] for b in cfg["ashby"]["boards"]}
    assert ashby_slugs == {"xero", "airwallex", "siteminder", "supabase", "notion"}
    assert "vercel" not in ashby_slugs
    assert "zip" not in ashby_slugs
    assert "nous" not in ashby_slugs

    lever_slugs = {b["slug"] for b in cfg["lever"]["boards"]}
    assert lever_slugs == {"palantir", "meesho", "ninjavan", "paytm"}
    assert "spotter" not in lever_slugs

    workday_boards = cfg["workday"]["boards"]
    workday_tenants = {b["tenant"] for b in workday_boards}
    assert {
        "cba",
        "nab",
        "rba",
        "grantthorntonaus",
        "bdoau",
        "transurban",
        "cochlear",
        "usyd",
        "uq",
        "mq",
    } <= workday_tenants
    by_tenant = {b["tenant"]: b for b in workday_boards}
    assert (
        by_tenant["usyd"]["shard"],
        by_tenant["usyd"]["site"],
    ) == ("wd105", "USYD_EXTERNAL_CAREER_SITE")
    assert (by_tenant["uq"]["shard"], by_tenant["uq"]["site"]) == ("wd3", "uqcareers")
    assert (by_tenant["mq"]["shard"], by_tenant["mq"]["site"]) == ("wd3", "CareersatMQ")
    assert "telstra" not in workday_tenants
    assert "agl" not in workday_tenants

    assert {b["slug"] for b in cfg["teamtailor"]["boards"]} == {
        "petcircle-1744336448",
        "osome",
    }
    assert "up" not in {b["slug"] for b in cfg["teamtailor"]["boards"]}
    assert cfg["recruitee_xml"]["boards"] == []
    assert cfg["bamboohr"]["boards"] == []
    assert {b["slug"] for b in cfg["breezy"]["boards"]} == {"stake", "duolingo"}
    assert "prospa" not in {b["slug"] for b in cfg["breezy"]["boards"]}

    assert cfg["freehire"]["posted_within_days"] == 45

    getro_boards = cfg["getro_vc"]["boards"]
    assert {
        b["board_url"] for b in getro_boards
    } == {
        "https://jobs.airtree.vc/jobs",
        "https://jobs.blackbird.vc/jobs",
        "https://squarepeg.getro.com/jobs",
        "https://roles.folklore.vc/jobs",
        "https://jobs.one-ventures.com.au/jobs",
        "https://careers.antler.co/jobs",
    }
    assert {b["network"] for b in getro_boards} == {7418, 219, 243, 1730, 1028, 7715}
    assert cfg["getro_vc"]["rate_limit_rpm"] == 60

    arg = cfg["au_research_gov"]
    for key in ("iworkforsa", "ea_opportunities", "eightyk_hours", "predoc", "fri_careers"):
        assert key in arg and arg[key]["enabled"] is True
    assert arg["iworkforsa"]["api_url"].endswith("/iworkforsa/api/jobs.php")
    assert arg["eightyk_hours"]["app_id"] == "W6KM1UDIB3"
    assert arg["eightyk_hours"]["index"] == "jobs_prod"
    assert "https://www.predoc.org/opportunities" in arg["predoc"]["urls"]
    assert arg["fri_careers"]["url"].endswith("/careers")

    assert cfg["micro1"]["enabled"] is False

    specs = build_source_specs(cfg)
    ids = [s.source_id for s in specs]
    assert len(ids) == len(set(ids))
    for spec in specs:
        assert spec.kind in ADAPTERS, f"unregistered kind {spec.kind!r} for {spec.source_id}"
        if spec.enabled:
            assert spec.tier in ("fast", "slow", "email")

    by_id = {s.source_id: s for s in specs}
    for slug in ("airtree", "blackbird", "squarepeg", "folklore", "oneventures", "antler"):
        spec = by_id[f"getro_vc:{slug}"]
        assert spec.kind == "getro_vc"
        assert spec.enabled is True
        assert spec.tier == "slow"
        assert spec.config.get("board_url")
    for name in ("iworkforsa", "ea_opportunities", "eightyk_hours", "predoc", "fri_careers"):
        spec = by_id[f"au_research_gov:{name}"]
        assert spec.enabled is True
        assert spec.kind == name
    assert by_id["micro1"].enabled is False
    assert by_id["micro1"].kind == "micro1"

    # Prefix and kind/suffix source selection behavior.
    airtree = by_id["getro_vc:airtree"]
    iwork = by_id["au_research_gov:iworkforsa"]
    assert _matches_sources(airtree, ["getro_vc"])
    assert _matches_sources(airtree, ["getro_vc:airtree"])
    assert not _matches_sources(airtree, ["au_research_gov"])
    assert _matches_sources(iwork, ["au_research_gov"])
    assert _matches_sources(iwork, ["iworkforsa"])
    assert _matches_sources(iwork, ["au_research_gov:iworkforsa"])


def test_run_scan_tier_all_and_source_selection(store):
    gh_payload = {
        "jobs": [
            {
                "id": 501,
                "title": "Data Analyst",
                "absolute_url": "https://boards.greenhouse.io/quantium/jobs/501",
                "location": {"name": "Sydney"},
                "content": "<p>SQL</p>",
            }
        ]
    }
    homepage = (
        '<html><head><script id="__NEXT_DATA__" type="application/json">'
        '{"buildId":"BUILD_TIER","props":{"pageProps":{}}}'
        "</script></head></html>"
    )
    getro_payload = {
        "pageProps": {
            "initialState": {
                "jobs": {
                    "found": [
                        {
                            "id": 701,
                            "title": "Data Analyst",
                            "organization": {"name": "Acme AU", "slug": "acme-au"},
                            "locations": ["Remote"],
                            "workMode": "remote",
                            "slug": "701-data-analyst",
                            "url": "https://example.com/jobs/701",
                        }
                    ],
                    "total": 1,
                }
            }
        }
    }
    cfg = _make_cfg(
        {
            "defaults": {"max_retries": 0, "repost_window_days": 90},
            "greenhouse": {
                "enabled": True,
                "tier": "fast",
                "rate_limit_rpm": 0,
                "boards": [{"slug": "quantium", "company": "Quantium"}],
            },
            "getro_vc": {
                "enabled": True,
                "tier": "slow",
                "rate_limit_rpm": 0,
                "keywords": ["data"],
                "fetch_details": False,
                "boards": [
                    {
                        "slug": "airtree",
                        "company": "AirTree Ventures",
                        "board_url": "https://jobs.airtree.vc/jobs",
                    }
                ],
            },
        }
    )

    def ok_t0(raw):
        return Tier0Result(passed=True, priority_band="P1", freshness_score=90)

    with respx.mock(assert_all_called=False) as mock:
        gh_route = mock.get(
            "https://boards-api.greenhouse.io/v1/boards/quantium/jobs?content=true"
        ).mock(return_value=httpx.Response(200, json=gh_payload))
        home_route = mock.get("https://jobs.airtree.vc/jobs").mock(
            return_value=httpx.Response(200, text=homepage)
        )
        data_route = mock.get(
            "https://jobs.airtree.vc/_next/data/BUILD_TIER/jobs.json?q=data"
        ).mock(return_value=httpx.Response(200, json=getro_payload))

        # tier=all must not filter everything out; --source getro_vc selects
        # only the slow Getro board.
        summary = run_scan(
            cfg,
            store,
            tier="all",
            sources=["getro_vc"],
            t0_evaluator=ok_t0,
        )
        assert summary["sources_run"] == 1
        assert summary["sources_ok"] == 1
        assert summary["fetched"] == 1
        assert summary["new"] == 1
        assert home_route.call_count == 1
        assert data_route.call_count == 1
        assert gh_route.call_count == 0

        # --tier fast with a slow source selected runs nothing.
        summary_fast = run_scan(
            cfg,
            store,
            tier="fast",
            sources=["getro_vc"],
            t0_evaluator=ok_t0,
        )
        assert summary_fast["sources_run"] == 0

        # Prefix/suffix --source selection for a specific ATS board still works.
        summary_gh = run_scan(
            cfg,
            store,
            tier="all",
            sources=["greenhouse:quantium"],
            t0_evaluator=ok_t0,
        )
        assert summary_gh["sources_run"] == 1
        assert summary_gh["fetched"] == 1
        assert gh_route.call_count == 1


# ---------------------------------------------------------------------------
# Regression tests for review_p2a ingestion/canonicalization/burst fixes
# ---------------------------------------------------------------------------


def test_workday_numeric_req_id_before_title_segment():
    assert canonical.extract_ats_identity(
        "https://acme.wd3.myworkdayjobs.com/en-US/Careers/job/12345/Data-Analyst"
    ) == ("workday", "acme:wd3:careers", "12345")
    # Existing `<title>_<reqId>` suffix extraction must keep working.
    assert canonical.extract_ats_identity(
        "https://cba.wd3.myworkdayjobs.com/en-US/CommBank_Careers/job/"
        "Sydney-NSW/Data-Analyst_REQ-9001"
    ) == ("workday", "cba:wd3:commbank_careers", "REQ-9001")


def test_canonical_ats_host_matching_requires_dot_boundaries():
    assert canonical.extract_ats_identity(
        "https://evilgreenhouse.io/acme/jobs/123"
    ) == (None, None, None)
    assert canonical.extract_ats_identity(
        "https://seek.com.evil.com/job/12345678"
    ) == (None, None, None)
    assert canonical.extract_ats_identity(
        "https://jobs.ashbyhq.com.evil.com/xero/abc"
    ) == (None, None, None)
    assert canonical.extract_ats_identity(
        "https://prosple.com.evil.com/jobs/1"
    ) == (None, None, None)
    assert canonical.extract_ats_identity(
        "https://au.seek.com/job/12345678"
    ) == ("seek", "au", "12345678")
    assert canonical.extract_ats_identity(
        "https://www.seek.co.nz/job/87654321"
    ) == ("seek", "nz", "87654321")
    assert (
        canonical.classify_submission_tier(
            "https://evil.example/?next=https://boards.greenhouse.io/acme/jobs/1",
            None,
        )
        == SubmissionTier.TIER3_HUMAN_PACK
    )


def test_sources_yaml_trusted_senders_include_google_and_regional_seek():
    cfg_path = Path(__file__).resolve().parents[1] / "config" / "sources.yaml"
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    trusted = set(cfg["imap_alerts"]["trusted_senders"])
    assert {
        "google.com",
        "glassdoor.com.au",
        "au.seek.com",
        "seek.co.nz",
        "seek.com",
        "gradconnection.com",
        "prosple.com.au",
        "iworkfor.nsw.gov.au",
    } <= trusted


def _getro_homepage(build_id: str) -> str:
    return (
        '<html><head><script id="__NEXT_DATA__" type="application/json">'
        f'{{"buildId":"{build_id}","props":{{"pageProps":{{}}}}}}'
        "</script></head><body></body></html>"
    )


def test_getro_vc_job_url_uses_company_slug_from_listing():
    jobs_payload = {
        "pageProps": {
            "initialState": {
                "jobs": {
                    "found": [
                        {
                            "id": 301,
                            "title": "Data Analyst",
                            "organization": {"name": "Acme AU"},
                            "company_slug": "acme-au",
                            "company_name": "Acme AU",
                            "locations": ["Sydney, Australia"],
                            "workMode": "hybrid",
                            "slug": "job-1",
                        }
                    ]
                }
            }
        }
    }
    with respx.mock(assert_all_called=True) as mock:
        mock.get("https://jobs.airtree.vc/jobs").mock(
            return_value=httpx.Response(200, text=_getro_homepage("BUILD_SLUG"))
        )
        mock.get(
            "https://jobs.airtree.vc/_next/data/BUILD_SLUG/jobs.json?q=data"
        ).mock(return_value=httpx.Response(200, json=jobs_payload))
        src = GetroVcSource(
            "getro_vc:airtree",
            {
                "board_url": "https://jobs.airtree.vc/jobs",
                "keywords": ["data"],
                "fetch_details": False,
                "rate_limit_rpm": 0,
            },
        )
        try:
            jobs = src.fetch()
        finally:
            src.close()
    assert len(jobs) == 1
    job = jobs[0]
    assert job.url == "https://jobs.airtree.vc/companies/acme-au/jobs/job-1"
    assert job.apply_url == job.url


def test_getro_vc_does_not_refetch_rejected_listing_detail_across_keywords():
    jobs_payload = {
        "pageProps": {
            "initialState": {
                "jobs": {
                    "found": [
                        {
                            "id": 401,
                            "title": "Data Analyst",
                            "organization": {"name": "London Co", "slug": "london-co"},
                            "locations": [],
                            "slug": "401-data-analyst",
                        }
                    ]
                }
            }
        }
    }
    detail_payload = {
        "pageProps": {
            "initialState": {
                "jobs": {
                    "currentJob": {
                        "id": 401,
                        "title": "Data Analyst",
                        "slug": "401-data-analyst",
                        "organization": {"name": "London Co", "slug": "london-co"},
                        "locations": [{"name": "London, UK"}],
                        "workMode": "on_site",
                    }
                }
            }
        }
    }
    with respx.mock(assert_all_called=True) as mock:
        mock.get("https://jobs.airtree.vc/jobs").mock(
            return_value=httpx.Response(200, text=_getro_homepage("BUILD_DEDUPE"))
        )
        mock.get(
            "https://jobs.airtree.vc/_next/data/BUILD_DEDUPE/jobs.json?q=data"
        ).mock(return_value=httpx.Response(200, json=jobs_payload))
        mock.get(
            "https://jobs.airtree.vc/_next/data/BUILD_DEDUPE/jobs.json?q=analyst"
        ).mock(return_value=httpx.Response(200, json=jobs_payload))
        detail_route = mock.get(
            "https://jobs.airtree.vc/_next/data/BUILD_DEDUPE/companies/"
            "london-co/jobs/401-data-analyst.json"
        ).mock(return_value=httpx.Response(200, json=detail_payload))
        src = GetroVcSource(
            "getro_vc:airtree",
            {
                "board_url": "https://jobs.airtree.vc/jobs",
                "keywords": ["data", "analyst"],
                "fetch_details": True,
                "max_detail_fetches": 5,
                "rate_limit_rpm": 0,
            },
        )
        try:
            jobs = src.fetch()
        finally:
            src.close()
        assert detail_route.call_count == 1
    assert jobs == []


def test_fri_careers_does_not_invent_location_from_topic_tags():
    listing_html = """
    <html><body>
      <div class="list">
        <div class="item">
          <a href="/careers/research-assistant"></a>
          <div class="title">Research Assistant</div>
          <ul class="tags"><li>Part Time</li><li>Research</li><li>Economics</li></ul>
          <div class="apply">Apply</div>
        </div>
      </div>
    </body></html>
    """
    with respx.mock(assert_all_called=True) as mock:
        mock.get("https://forecastingresearch.org/careers").mock(
            return_value=httpx.Response(200, text=listing_html)
        )
        src = FriCareersSource(
            "au_research_gov:fri_careers",
            {
                "url": "https://forecastingresearch.org/careers",
                "fetch_details": False,
                "rate_limit_rpm": 0,
            },
        )
        try:
            jobs = src.fetch()
        finally:
            src.close()
    assert len(jobs) == 1
    assert jobs[0].location == ""
    assert jobs[0].remote_mode.value == "unknown"


def test_80k_hours_paginates_and_handles_string_location_type():
    seen_bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_bodies.append(body)
        page = int(body.get("page") or 0)
        return httpx.Response(
            200,
            json={
                "hits": [
                    {
                        "objectID": f"80k-{page}",
                        "title": "Research Assistant",
                        "company_name": "Econ Org",
                        "tags_location_80k": ["London, UK"],
                        "tags_country": ["UK"],
                        "tags_location_type": (
                            "Remote" if page == 0 else ["Remote"]
                        ),
                        "url_external": f"https://example.com/jobs/{page}",
                    }
                ],
                "nbPages": 10,
                "nbHits": 10,
            },
        )

    with respx.mock(assert_all_called=True) as mock:
        mock.post(
            "https://W6KM1UDIB3-dsn.algolia.net/1/indexes/jobs_prod/query"
        ).mock(side_effect=handler)
        src = EightyKHoursSource(
            "au_research_gov:eightyk_hours",
            {
                "app_id": "W6KM1UDIB3",
                "api_key": "test-key",
                "index": "jobs_prod",
                "queries": ["economics"],
                "rate_limit_rpm": 0,
            },
        )
        try:
            jobs = src.fetch()
        finally:
            src.close()

    # Default bound is 5 pages even when nbPages says 10.
    assert len(seen_bodies) == 5
    assert seen_bodies[0] == {"query": "economics", "hitsPerPage": 50}
    assert [body.get("page") for body in seen_bodies] == [None, 1, 2, 3, 4]
    assert [job.external_id for job in jobs] == [f"80k-{i}" for i in range(5)]
    assert all(job.remote_mode.value == "remote" for job in jobs)
    assert "Remote" in jobs[0].location


def _scan_cfg() -> SimpleNamespace:
    return _make_cfg(
        {
            "greenhouse": {
                "enabled": True,
                "tier": "fast",
                "rate_limit_rpm": 0,
                "boards": [{"slug": "quantium", "company": "Quantium"}],
            }
        }
    )


def _ok_t0(raw):
    return Tier0Result(passed=True, priority_band="P1", freshness_score=90)


def test_run_scan_uses_batch_connection_for_job_burst(store, monkeypatch):
    titles = [
        "Zoologist",
        "Chemist",
        "Geologist",
        "Librarian",
        "Architect",
        "Botanist",
        "Economist",
        "Historian",
        "Musician",
        "Pharmacist",
        "Physicist",
        "Sociologist",
        "Veterinarian",
        "Cartographer",
        "Meteorologist",
        "Translator",
        "Illustrator",
        "Photographer",
        "Carpenter",
        "Electrician",
        "Plumber",
        "Mechanic",
        "Welder",
        "Surveyor",
        "Optometrist",
    ]
    job_count = len(titles)
    payload = {
        "jobs": [
            {
                "id": i,
                "title": title,
                "absolute_url": f"https://boards.greenhouse.io/quantium/jobs/{i}",
                "location": {"name": "Sydney, NSW"},
                "content": "<p>SQL</p>",
            }
            for i, title in enumerate(titles, start=1)
        ]
    }
    connect_calls = 0
    orig_connect = store.connect

    def counting_connect():
        nonlocal connect_calls
        connect_calls += 1
        return orig_connect()

    batch_entries = 0
    orig_batch = store.batch_connection

    @contextmanager
    def counting_batch():
        nonlocal batch_entries
        batch_entries += 1
        with orig_batch():
            yield

    monkeypatch.setattr(store, "connect", counting_connect)
    monkeypatch.setattr(store, "batch_connection", counting_batch)

    with respx.mock(assert_all_called=True) as mock:
        mock.get(
            "https://boards-api.greenhouse.io/v1/boards/quantium/jobs?content=true"
        ).mock(return_value=httpx.Response(200, json=payload))
        summary = run_scan(_scan_cfg(), store, t0_evaluator=_ok_t0)
    assert summary["new"] == job_count
    assert summary["sources_ok"] == 1
    assert summary["job_errors"] == 0
    assert batch_entries >= 1
    # With a single pooled batch connection the burst creates a handful of
    # connections rather than ~5 per job.
    assert connect_calls <= 12


def test_run_scan_isolates_per_job_upsert_and_eval_errors(store, monkeypatch):
    jobs = [
        (1, "Good Role One"),
        (2, "Upsert Boom"),
        (3, "Eval Boom"),
        (4, "Good Role Four"),
    ]
    payload = {
        "jobs": [
            {
                "id": job_id,
                "title": title,
                "absolute_url": f"https://boards.greenhouse.io/quantium/jobs/{job_id}",
                "location": {"name": "Sydney, NSW"},
                "content": "<p>SQL</p>",
            }
            for job_id, title in jobs
        ]
    }
    orig_upsert = store.upsert_job_and_sighting

    def flaky_upsert(**kwargs):
        if kwargs.get("title") == "Upsert Boom":
            raise RuntimeError("simulated upsert failure")
        return orig_upsert(**kwargs)

    def flaky_t0(raw):
        if raw.title == "Eval Boom":
            raise RuntimeError("simulated evaluator failure")
        return _ok_t0(raw)

    monkeypatch.setattr(store, "upsert_job_and_sighting", flaky_upsert)
    with respx.mock(assert_all_called=True) as mock:
        mock.get(
            "https://boards-api.greenhouse.io/v1/boards/quantium/jobs?content=true"
        ).mock(return_value=httpx.Response(200, json=payload))
        summary = run_scan(_scan_cfg(), store, t0_evaluator=flaky_t0)

    assert summary["sources_ok"] == 1
    assert summary["sources_failed"] == 0
    assert summary["job_errors"] == 2
    assert summary["new"] == 3
    source_result = summary["source_results"]["greenhouse:quantium"]
    assert source_result["status"] == "ok"
    assert source_result["job_errors"] == 2
    by_title = {job["title"]: job for job in store.list_jobs(limit=10)}
    assert set(by_title) == {"Good Role One", "Eval Boom", "Good Role Four"}
    assert by_title["Good Role One"]["pipeline_state"] == "t1_pending"
    assert by_title["Good Role Four"]["pipeline_state"] == "t1_pending"
    assert by_title["Eval Boom"]["pipeline_state"] == "error"


def test_run_scan_recovers_stranded_new_job_missing_t0_flags(store):
    job_id, is_new, _ = store.upsert_job_and_sighting(
        canonical_key="url:stranded-t0",
        canonical_url="https://example.com/jobs/stranded",
        apply_url="https://example.com/jobs/stranded",
        company="Acme",
        company_norm="acme",
        title="Stranded Analyst",
        title_norm="stranded analyst",
        location="Sydney",
        remote_mode="unknown",
        employment_type=None,
        seniority=None,
        salary_min=None,
        salary_max=None,
        salary_currency=None,
        salary_period=None,
        posted_at=None,
        deadline_at=None,
        description_md="Analyse data",
        description_hash="hash",
        language="en",
        ats_vendor=None,
        ats_slug=None,
        ats_job_id=None,
        is_direct_employer=True,
        applicant_count=None,
        source_id="greenhouse:quantium",
        external_key="stranded-ext",
        source_job_id="stranded-ext",
        raw_url="https://example.com/jobs/stranded",
    )
    assert is_new
    row = store.get_job(job_id)
    assert row["pipeline_state"] == "new"
    assert row["t0_flags_json"] == "{}"

    seen: list[str] = []

    def ok_t0(job):
        seen.append(job["title"])
        return Tier0Result(passed=True, priority_band="P1", freshness_score=90)

    summary = run_scan(_make_cfg({}), store, t0_evaluator=ok_t0)
    assert summary["t0_recovered"] == 1
    assert seen == ["Stranded Analyst"]
    job = store.get_job(job_id)
    assert job["pipeline_state"] == "t1_pending"
    assert json.loads(job["t0_flags_json"])["passed"] is True
