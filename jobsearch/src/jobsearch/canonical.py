"""URL canonicalization, company/title normalization, ATS identity, and tiering.

All helpers in this module are deterministic and zero-token (pure Python).
"""

from __future__ import annotations

import hashlib
import re
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

from jobsearch.models import RawJob, SubmissionTier

# Query parameters that are pure tracking noise and never alter job identity.
_TRACKING_PARAMS = {
    "gh_src",
    "ashby_jid",
    "fbclid",
    "gclid",
    "gclsrc",
    "dclid",
    "msclkid",
    "mc_cid",
    "mc_eid",
    "_ga",
    "_gl",
    "igshid",
    "yclid",
    "trk",
    "trkinfo",
    "trackingid",
    "refid",
    "source",
}


def _is_tracking_param(name: str) -> bool:
    low = name.lower()
    if low.startswith("utm_"):
        return True
    if low in _TRACKING_PARAMS:
        return True
    if low.startswith("utm-"):
        return True
    return False


def canonicalize_url(url: str) -> str:
    """Canonicalize a job URL.

    - lowercases scheme and host, drops default ports
    - removes tracking params (utm_*, gh_src, ashby_jid, click IDs, ...)
    - sorts remaining query params for stable hashing
    - drops fragments and normalizes duplicate / trailing slashes
    """
    if not url:
        return ""
    raw = str(url).strip()
    if not raw:
        return ""

    # Non-hierarchical URLs (mailto:, tel:) are only lightly normalized.
    if raw.lower().startswith(("mailto:", "tel:")):
        scheme, _, rest = raw.partition(":")
        return f"{scheme.lower()}:{rest.strip()}"

    try:
        parts = urlsplit(raw)
    except ValueError:
        return raw.rstrip("/")

    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        # Try to tolerate scheme-less URLs by treating them as https.
        if not parts.scheme and parts.netloc == "" and "." in parts.path:
            return canonicalize_url("https://" + raw)
        return raw.rstrip("/")

    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        return raw.rstrip("/")

    netloc = host
    try:
        port = parts.port
    except ValueError:
        port = None
    if port and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        netloc = f"{host}:{port}"

    path = re.sub(r"/{2,}", "/", unquote(parts.path or ""))
    if path in ("", "/"):
        path = ""
    else:
        path = path.rstrip("/")

    query_pairs = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not _is_tracking_param(k)
    ]
    query_pairs.sort(key=lambda kv: (kv[0].lower(), kv[1]))
    query = urlencode(query_pairs, doseq=True)

    return urlunsplit((scheme, netloc, path, query, ""))


# Legal entity suffixes to strip when normalizing company names.
_LEGAL_SUFFIX_PATTERNS = re.compile(
    r"(?:(?<![a-z0-9])"
    r"(?:pty\.?\s*ltd\.?|pty\.?\s*limited|proprietary\s+limited|"
    r"incorporated|corporation|limited|gmbh|plc|llc|llp|"
    r"a/s|aps|inc\.?|ltd\.?|corp\.?)"
    r"(?![a-z0-9]))",
    re.IGNORECASE,
)


def normalize_text(text: str) -> str:
    """Normalize company/title text for matching.

    Lowercases, strips common corporate legal suffixes (Pty Ltd, Inc, Limited,
    Ltd, A/S, ApS, LLC, ...), converts punctuation to spaces, and collapses
    whitespace.
    """
    if not text:
        return ""
    s = str(text).lower().strip()
    # Remove suffixes before punctuation so "A/S" and "Pty. Ltd." work.
    s = re.sub(
        r"(?<![a-z0-9])pty\.?\s*ltd\.?(?![a-z0-9])",
        " ",
        s,
    )
    s = re.sub(
        r"(?<![a-z0-9])pty\.?\s*limited(?![a-z0-9])",
        " ",
        s,
    )
    s = re.sub(
        r"(?<![a-z0-9])proprietary\s+limited(?![a-z0-9])",
        " ",
        s,
    )
    s = _LEGAL_SUFFIX_PATTERNS.sub(" ", s)
    s = re.sub(r"[^0-9a-z\u00c0-\uffff]+", " ", s, flags=re.UNICODE)
    s = re.sub(r"\s+", " ", s).strip()
    return s


_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")


def _clean_slug(value: str | None) -> str | None:
    if not value:
        return None
    v = unquote(str(value)).strip().strip("/").lower()
    return v or None


def _clean_id(value: Any) -> str | None:
    if value is None:
        return None
    v = unquote(str(value)).strip().strip("/")
    return v or None


def _host_matches(host: str, domain: str) -> bool:
    """Match an already-lowercased host against a domain on a dot boundary."""
    h = (host or "").lower().rstrip(".")
    d = (domain or "").lower().rstrip(".")
    return bool(h and d and (h == d or h.endswith("." + d)))


_WORKDAY_REQ_ID_RE = re.compile(
    r"^(?:[A-Za-z]{1,8}[-_]?)?\d+(?:[-_]\d+)?[A-Za-z]{0,4}$"
)


def _looks_like_workday_req_id(segment: str) -> bool:
    if not segment:
        return False
    return bool(_WORKDAY_REQ_ID_RE.fullmatch(segment.strip()))


def _path_segments(path: str) -> list[str]:
    return [unquote(s) for s in (path or "").split("/") if s]


def _query_dict(query: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in parse_qsl(query, keep_blank_values=True):
        out.setdefault(k.lower(), v)
    return out


def extract_ats_identity(url: str) -> tuple[str | None, str | None, str | None]:
    """Extract ``(ats_vendor, ats_slug, ats_job_id)`` from a job URL.

    Supports Greenhouse (US + EU), Ashby, Lever (US + EU), Workday, Teamtailor,
    Recruitee, BambooHR, Breezy, Workable, SmartRecruiters, SEEK, LinkedIn and
    Indeed (plus a few alert-only portals such as Glassdoor/Prosple/APSJobs).
    Unknown URLs return ``(None, None, None)``.
    """
    if not url:
        return None, None, None
    try:
        parts = urlsplit(str(url).strip())
    except ValueError:
        return None, None, None
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        return None, None, None
    segs = _path_segments(parts.path)
    qs = _query_dict(parts.query)

    # -- Greenhouse (US + EU) ------------------------------------------------
    if _host_matches(host, "greenhouse.io"):
        if "embed" in segs and "job_app" in segs:
            slug = _clean_slug(qs.get("for"))
            job_id = _clean_id(qs.get("token"))
            return ("greenhouse", slug, job_id) if slug else (None, None, None)
        if "boards" in segs:
            idx = segs.index("boards")
            # /v1/boards/{slug}/jobs/{id}
            if idx + 1 < len(segs):
                slug = _clean_slug(segs[idx + 1])
                job_id = None
                if "jobs" in segs[idx + 2 :]:
                    jidx = segs.index("jobs", idx + 2)
                    if jidx + 1 < len(segs):
                        job_id = _clean_id(segs[jidx + 1])
                if slug:
                    return ("greenhouse", slug, job_id)
        if segs:
            slug = _clean_slug(segs[0])
            job_id = None
            if "jobs" in segs:
                jidx = segs.index("jobs")
                if jidx + 1 < len(segs):
                    job_id = _clean_id(segs[jidx + 1])
            elif len(segs) >= 2 and host.startswith(("boards.", "job-boards.")):
                job_id = _clean_id(segs[1])
            if slug:
                return ("greenhouse", slug, job_id)

    # -- Ashby ---------------------------------------------------------------
    if _host_matches(host, "ashbyhq.com"):
        if "job-board" in segs:
            idx = segs.index("job-board")
            slug = _clean_slug(segs[idx + 1]) if idx + 1 < len(segs) else None
            if slug:
                return ("ashby", slug, None)
        if host.startswith("jobs.") and segs:
            slug = _clean_slug(segs[0])
            job_id = None
            if len(segs) > 1 and segs[1].lower() not in ("application", "apply"):
                job_id = _clean_id(segs[1])
            if not job_id:
                job_id = _clean_id(qs.get("ashby_jid"))
            if slug:
                return ("ashby", slug, job_id)

    # -- Lever ---------------------------------------------------------------
    if _host_matches(host, "lever.co"):
        if "postings" in segs:
            idx = segs.index("postings")
            slug = _clean_slug(segs[idx + 1]) if idx + 1 < len(segs) else None
            job_id = _clean_id(segs[idx + 2]) if idx + 2 < len(segs) else None
            if slug:
                return ("lever", slug, job_id)
        if segs:
            slug = _clean_slug(segs[0])
            job_id = None
            if len(segs) > 1 and segs[1].lower() not in ("apply",):
                job_id = _clean_id(segs[1])
            if slug:
                return ("lever", slug, job_id)

    # -- Workday -------------------------------------------------------------
    wd_match = re.match(
        r"^(?P<tenant>[a-z0-9-]+)\.(?P<shard>wd\d+)\.myworkdayjobs\.com$", host
    )
    if wd_match:
        tenant = wd_match.group("tenant")
        shard = wd_match.group("shard")
        work = list(segs)
        # Strip optional locale prefix (en-US, en-GB, fr, ...)
        if work and re.match(r"^[a-z]{2}(?:-[a-z]{2})?$", work[0], re.IGNORECASE):
            work = work[1:]
        site = work[0] if work else ""
        rest = work[1:] if work else []
        job_id = None
        for marker in ("job", "details"):
            if marker in rest:
                idx = rest.index(marker)
                tail = [
                    s
                    for s in rest[idx + 1 :]
                    if s.lower() not in ("apply", "autofill", "login", "applynow")
                ]
                if tail:
                    last = tail[-1]
                    if "_" in last:
                        suffix = last.rsplit("_", 1)[-1].strip()
                        job_id = _clean_id(suffix or last)
                    if not job_id:
                        # Workday v2 paths may be /job/<reqId>/<title-slug>.
                        for segment in tail:
                            if _looks_like_workday_req_id(segment):
                                job_id = _clean_id(segment)
                                break
                    if not job_id:
                        job_id = _clean_id(tail[0])
                break
        if not job_id:
            job_id = _clean_id(qs.get("jobreqid") or qs.get("reqid") or qs.get("jobid"))
        slug = _clean_slug(f"{tenant}:{shard}:{site}") if site else _clean_slug(f"{tenant}:{shard}")
        if slug:
            return ("workday", slug, job_id)

    # -- Teamtailor ----------------------------------------------------------
    if host == "teamtailor.com" or host.endswith(".teamtailor.com"):
        sub = host.split(".")[0]
        slug = _clean_slug(sub) if sub not in ("www", "teamtailor") else None
        job_id = None
        if "jobs" in segs:
            idx = segs.index("jobs")
            if idx + 1 < len(segs):
                segment = segs[idx + 1]
                m = re.match(r"^(\d+)(?:-|$)", segment)
                job_id = _clean_id(m.group(1) if m else segment)
        elif len(segs) >= 2 and segs[0].isdigit():
            job_id = _clean_id(segs[0])
        if slug:
            return ("teamtailor", slug, job_id)

    # -- Recruitee -----------------------------------------------------------
    if _host_matches(host, "recruitee.com"):
        slug = _clean_slug(host.split(".")[0])
        job_id = None
        if "o" in segs:
            idx = segs.index("o")
            if idx + 1 < len(segs):
                job_id = _clean_id(segs[idx + 1])
        elif segs:
            job_id = _clean_id(segs[-1])
        if slug:
            return ("recruitee", slug, job_id)

    # -- BambooHR ------------------------------------------------------------
    if _host_matches(host, "bamboohr.com"):
        slug = _clean_slug(host.split(".")[0])
        job_id = None
        for marker in ("careers", "jobs"):
            if marker in segs:
                idx = segs.index(marker)
                tail = [
                    s
                    for s in segs[idx + 1 :]
                    if s.lower() not in ("list", "detail", "apply", "job")
                ]
                if tail:
                    numeric = [s for s in tail if re.fullmatch(r"[a-zA-Z0-9_-]+", s)]
                    job_id = _clean_id(numeric[-1] if numeric else None)
                break
        if slug:
            return ("bamboohr", slug, job_id)

    # -- Breezy HR -----------------------------------------------------------
    if host.endswith(".breezy.hr") or host == "breezy.hr":
        slug = _clean_slug(host.split(".")[0]) if host != "breezy.hr" else None
        job_id = None
        if "p" in segs:
            idx = segs.index("p")
            if idx + 1 < len(segs):
                segment = segs[idx + 1]
                if "-" in segment and len(segment.split("-", 1)[0]) >= 5:
                    job_id = _clean_id(segment.split("-", 1)[0])
                else:
                    job_id = _clean_id(segment)
        if slug:
            return ("breezy", slug, job_id)

    # -- Workable ------------------------------------------------------------
    if host == "apply.workable.com" or host.endswith(".workable.com"):
        slug = None
        rest = list(segs)
        if host == "apply.workable.com" or host.endswith(".apply.workable.com"):
            if rest:
                slug = _clean_slug(rest[0])
                rest = rest[1:]
        else:
            slug = _clean_slug(host.split(".")[0])
        job_id = None
        for marker in ("j", "jobs"):
            if marker in rest:
                idx = rest.index(marker)
                if idx + 1 < len(rest):
                    job_id = _clean_id(rest[idx + 1])
                    break
        if slug:
            return ("workable", slug, job_id)

    # -- SmartRecruiters -----------------------------------------------------
    if _host_matches(host, "smartrecruiters.com"):
        slug = None
        job_id = None
        if segs:
            slug = _clean_slug(segs[0])
            if len(segs) > 1:
                segment = segs[1]
                if segment.lower() in ("job", "jobs") and len(segs) > 2:
                    segment = segs[2]
                m = re.match(r"^(\d+)(?:-|$)", segment)
                job_id = _clean_id(m.group(1) if m else segment)
        if slug:
            return ("smartrecruiters", slug, job_id)

    # -- SEEK ----------------------------------------------------------------
    if (
        _host_matches(host, "seek.com.au")
        or _host_matches(host, "seek.co.nz")
        or _host_matches(host, "seek.com")
    ):
        slug = (
            "nz"
            if _host_matches(host, "seek.co.nz") or host.startswith("nz.")
            else "au"
        )
        job_id = None
        if "job" in segs:
            idx = segs.index("job")
            if idx + 1 < len(segs):
                m = re.match(r"^(\d+)", segs[idx + 1])
                job_id = _clean_id(m.group(1) if m else segs[idx + 1])
        return ("seek", slug, job_id)

    # -- LinkedIn ------------------------------------------------------------
    if host == "linkedin.com" or host.endswith(".linkedin.com"):
        job_id = None
        if "view" in segs:
            idx = segs.index("view")
            if idx + 1 < len(segs):
                segment = segs[idx + 1]
                m = re.search(r"(\d{5,})", segment)
                if m:
                    job_id = m.group(1)
                elif segment:
                    job_id = _clean_id(segment)
        if not job_id and "jobid" in qs:
            job_id = _clean_id(qs.get("jobid"))
        if not job_id and "currentjobid" in qs:
            job_id = _clean_id(qs.get("currentjobid"))
        if not job_id:
            for marker in ("jobs", "job-posting"):
                if marker in segs:
                    idx = segs.index(marker)
                    if idx + 1 < len(segs):
                        m = re.search(r"(\d{5,})", segs[idx + 1])
                        if m:
                            job_id = m.group(1)
                            break
        return ("linkedin", "jobs", job_id)

    # -- Indeed --------------------------------------------------------------
    if host == "indeed.com" or host.endswith(".indeed.com"):
        job_id = _clean_id(qs.get("jk") or qs.get("vjk"))
        if not job_id and "job" in segs:
            idx = segs.index("job")
            if idx + 1 < len(segs):
                job_id = _clean_id(segs[idx + 1])
        if not job_id and len(segs) >= 2 and segs[0].lower() in ("viewjob", "job"):
            job_id = _clean_id(segs[-1])
        if job_id and re.fullmatch(r"[0-9a-fA-F]+", job_id):
            job_id = job_id.lower()
        return ("indeed", "indeed", job_id)

    # -- Glassdoor -----------------------------------------------------------
    if (
        host == "glassdoor.com"
        or host == "glassdoor.com.au"
        or host.endswith((".glassdoor.com", ".glassdoor.com.au"))
    ):
        job_id = _clean_id(
            qs.get("joblistingid") or qs.get("jl") or qs.get("job_listing_id")
        )
        if not job_id:
            m = re.search(
                r"(?:JV_IC|JV_)(\d{6,})", parts.path or "", re.IGNORECASE
            )
            if m:
                job_id = _clean_id(m.group(1))
        return ("glassdoor", "glassdoor", job_id)

    # -- Prosple -------------------------------------------------------------
    if _host_matches(host, "prosple.com"):
        job_id = _clean_id(qs.get("opportunityid") or qs.get("opportunity_id"))
        if not job_id and segs:
            job_id = _clean_id(segs[-1])
        slug = _clean_slug(host)
        if "graduate-employers" in segs:
            idx = segs.index("graduate-employers")
            if (
                idx + 2 < len(segs)
                and segs[idx + 1]
                and segs[idx + 2].lower().startswith("jobs")
            ):
                slug = _clean_slug(segs[idx + 1]) or slug
        return ("prosple", slug, job_id)

    # -- APS Jobs ------------------------------------------------------------
    if _host_matches(host, "apsjobs.gov.au"):
        job_id = _clean_id(
            qs.get("id")
            or qs.get("jobid")
            or qs.get("job-id")
            or qs.get("recordid")
            or qs.get("record-id")
        )
        if not job_id and segs:
            last = segs[-1]
            if re.fullmatch(r"[A-Za-z0-9]{15,18}", last):
                job_id = _clean_id(last)
        return ("apsjobs", "apsjobs", job_id)

    # -- I Work For NSW ------------------------------------------------------
    if _host_matches(host, "iworkfor.nsw.gov.au"):
        job_id = None
        if "job" in segs:
            idx = segs.index("job")
            if idx + 1 < len(segs):
                job_id = _clean_id(segs[idx + 1])
        elif segs:
            job_id = _clean_id(segs[-1])
        return ("iworkfornsw", "nsw", job_id)

    # -- Hatch ---------------------------------------------------------------
    if _host_matches(host, "hatch.team"):
        job_id = None
        if segs:
            last = segs[-1]
            m = re.search(r"-job_([A-Za-z0-9]+)$", last, re.IGNORECASE)
            if m:
                job_id = _clean_id(m.group(1))
            elif last.lower() not in ("jobs", "job"):
                job_id = _clean_id(last)
        return ("hatch", "hatch", job_id)

    return None, None, None


def build_canonical_key(raw: RawJob) -> tuple[str, str]:
    """Return ``(canonical_key, canonical_url)`` for a RawJob.

    Uses ``ats:{vendor}:{slug}:{job_id}`` whenever a full ATS identity is known,
    otherwise falls back to ``url:{sha256(canonical_url)[:20]}``.
    """
    canonical_url = canonicalize_url(raw.url or raw.apply_url or "")

    vendor = (raw.ats_vendor or "").strip().lower() or None
    slug = _clean_slug(raw.ats_slug)
    job_id = _clean_id(raw.ats_job_id)

    if not (vendor and slug and job_id):
        for candidate in (raw.apply_url, raw.url):
            if not candidate:
                continue
            v, s, j = extract_ats_identity(candidate)
            if v and s and j:
                vendor, slug, job_id = v, s, j
                break
            if not vendor and v:
                vendor = v
            if not slug and s:
                slug = s
            if not job_id and j:
                job_id = j

    if vendor and slug and job_id:
        key = f"ats:{vendor}:{slug}:{job_id}"
    else:
        digest = hashlib.sha256(canonical_url.encode("utf-8")).hexdigest()[:20]
        key = f"url:{digest}"
    return key, canonical_url


def classify_submission_tier(
    apply_url: str | None,
    ats_vendor: str | None,
) -> SubmissionTier:
    """Route a job to its submission tier based on apply URL / ATS vendor."""
    url = (apply_url or "").strip()
    low_url = url.lower()
    if low_url.startswith("mailto:"):
        return SubmissionTier.TIER1_EMAIL

    vendor = (ats_vendor or "").strip().lower()
    if not vendor and url:
        detected, _, _ = extract_ats_identity(url)
        vendor = (detected or "").lower()

    if vendor in ("greenhouse", "lever", "ashby"):
        return SubmissionTier.TIER2_ATS_PREFILL

    if url:
        try:
            host = (urlsplit(url).hostname or "").lower().rstrip(".")
        except ValueError:
            host = ""
        if host and any(
            _host_matches(host, domain)
            for domain in ("greenhouse.io", "lever.co", "ashbyhq.com")
        ):
            return SubmissionTier.TIER2_ATS_PREFILL

    return SubmissionTier.TIER3_HUMAN_PACK
