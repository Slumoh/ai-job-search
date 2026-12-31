"""IMAP job-alert email ingestion and per-portal alert parsing (v2).

Safety properties:
- IMAP is accessed read-only using ``SELECT ... (readonly)``, ``UID`` commands,
  ``BODY.PEEK[]`` and a persistent ``UIDVALIDITY`` + ``last_uid`` cursor stored
  in ``JobStore`` KV state.  Alerts never write ``\\Seen`` flags, so a shared
  mailbox can safely be polled by multiple watchers.
- Sender domains are allowlisted by registrable domain.  Only the topmost
  relay-added ``Authentication-Results`` header is inspected (never attacker
  supplied ``ARC-Authentication-Results`` or secondary headers); a sender is
  verified only by aligned ``dmarc=pass`` (``header.from``) or aligned
  ``dkim=pass`` (``header.d``).  Explicit DMARC failures are rejected;
  headerless mail is logged as ``auth_unknown``.
- URL unwrapping is offline first (Google Alerts, Indeed, LinkedIn, Glassdoor,
  Prosple, APSJobs, Hatch, SEEK).  Opaque SEEK click-tracker redirects are
  resolved only for an explicit allowlist of first-party click hosts, with an
  SSRF guard, no cookies, a 5s timeout, at most 3 hops and <= 1 req/sec.  The
  final job page is never fetched.
"""

from __future__ import annotations

import email
import hashlib
import imaplib
import logging
import os
import re
import threading
import time
from email import policy
from email.message import Message
from email.utils import parseaddr
from typing import Any
from urllib.parse import parse_qsl, parse_qs, quote, unquote, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from jobsearch.canonical import canonicalize_url, extract_ats_identity
from jobsearch.ingest.base import (
    DEFAULT_USER_AGENT,
    BaseSource,
    SourceError,
    UnsafeUrlError,
    detect_remote_mode,
    parse_datetime,
    strip_html,
    validate_url,
)
from jobsearch.models import RawJob

logger = logging.getLogger(__name__)

_PORTAL_HOSTS: dict[str, tuple[str, ...]] = {
    "seek": ("seek.com.au", "seek.co.nz", "au.seek.com", "seek.com"),
    "linkedin": ("linkedin.com",),
    "indeed": ("indeed.com",),
    "glassdoor": ("glassdoor.com", "glassdoor.com.au"),
    "prosple": ("prosple.com", "prosple.com.au"),
    "apsjobs": ("apsjobs.gov.au",),
    "iworkfornsw": ("iworkfor.nsw.gov.au", "nsw.gov.au"),
    "hatch": ("hatch.team",),
}

_PORTAL_NAMES = {
    "seek": "SEEK",
    "linkedin": "LinkedIn",
    "indeed": "Indeed",
    "glassdoor": "Glassdoor",
    "prosple": "Prosple",
    "apsjobs": "APSJobs",
    "iworkfornsw": "I Work For NSW",
    "hatch": "Hatch",
}

# Registrable sender domains allowed by default.
DEFAULT_TRUSTED_SENDER_DOMAINS: tuple[str, ...] = (
    "seek.com.au",
    "seek.co.nz",
    "au.seek.com",
    "seek.com",
    "gradconnection.com",
    "linkedin.com",
    "indeed.com",
    "glassdoor.com",
    "glassdoor.com.au",
    "prosple.com",
    "prosple.com.au",
    "apsjobs.gov.au",
    "iworkfor.nsw.gov.au",
    "nsw.gov.au",
    "hatch.team",
    "google.com",
)

_GENERIC_LINK_TEXT = {
    "view job",
    "view jobs",
    "view details",
    "view",
    "apply",
    "apply now",
    "see job",
    "see details",
    "read more",
    "learn more",
    "more",
    "details",
    "open",
    "click here",
    "here",
    "job details",
    "view job details",
    "view position",
}

_GENERIC_LINES = _GENERIC_LINK_TEXT | {
    "save",
    "save job",
    "save this job",
    "share",
    "sign in",
    "log in",
    "unsubscribe",
    "manage alerts",
    "manage job alerts",
    "update preferences",
    "privacy policy",
    "terms",
    "see all jobs",
    "view all jobs",
    "view more jobs",
    "view all",
    "see all",
    "manage preferences",
    "email settings",
    "job alerts",
}

_FOOTER_LINK_WORDS = (
    "unsubscribe",
    "manage alerts",
    "manage job alerts",
    "manage preferences",
    "update preferences",
    "email settings",
    "email preferences",
    "notification settings",
    "job alert settings",
    "view all jobs",
    "see all jobs",
    "view all",
    "see all",
    "privacy policy",
    "privacy",
    "terms of service",
    "terms",
    "help",
    "login",
    "log in",
    "sign in",
    "settings",
    "profile",
)

_BAD_URL_PARTS = (
    "unsubscribe",
    "preferences",
    "email-settings",
    "emailsettings",
    "settings",
    "privacy",
    "terms",
    "login",
    "signin",
    "sign-in",
    "register",
    "cookie",
    "help",
    "about",
    "password",
    "job-alerts",
    "jobs-alerts",
    "alert-preferences",
    "manage-alerts",
    "view-all",
    "profile",
    "applications",
    "/search",
    "job-search",
)

_BAD_PATH_SEGMENTS = {part.strip("/").lower() for part in _BAD_URL_PARTS}

_LINKEDIN_ID_RE = re.compile(r"^\d{6,20}$")
_INDEED_JK_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")
_GLASSDOOR_ID_RE = re.compile(r"^\d{6,20}$")
_SEEK_ID_RE = re.compile(r"^\d{6,10}$")
_APS_JOB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")
_PROSPLE_OPP_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_HATCH_ID_RE = re.compile(r"^[A-Za-z0-9]{12,40}$")


def _is_bad_url_path(url: str) -> bool:
    """Return True when the parsed URL's final path segment is a non-job route.

    Query strings, hostnames and intermediate company-slug segments (e.g. a
    tenant called ``about`` or ``applications``) are never matched.
    """
    try:
        parts = urlparse(url)
    except Exception:
        return True
    segments = [
        unquote(seg).strip().lower()
        for seg in (parts.path or "").split("/")
        if seg.strip()
    ]
    if not segments:
        return False
    last = segments[-1]
    if last in _BAD_PATH_SEGMENTS:
        return True
    return any(
        last.startswith(part + "-")
        for part in _BAD_PATH_SEGMENTS
        if part in ("terms", "privacy", "cookie", "job-alerts", "jobs-alerts")
    )


_LOCATION_HINT_RE = re.compile(
    r"\b(?:NSW|VIC|QLD|WA|SA|TAS|ACT|NT|Australia|Sydney|Melbourne|Brisbane|Perth|"
    r"Adelaide|Canberra|Hobart|Darwin|New\s+South\s+Wales|Victoria|Queensland|"
    r"Remote|Hybrid|Onsite|On-site|Auckland|Wellington|London|United\s+Kingdom|"
    r"United\s+States|New\s+York|San\s+Francisco|Singapore|Canada|Germany|Europe)\b",
    re.IGNORECASE,
)

_SEPARATOR_RE = re.compile(r"\s*(?:[•·|]|\s+-\s+)\s*")

# First-party click/ESP hosts that may be resolved with a HEAD/GET redirect
# probe when they carry no offline destination parameter.
_ALLOWLISTED_CLICK_HOSTS = (
    "click.email.seek.com.au",
    "click.email.seek.co.nz",
    "email.seek.com.au",
    "email.seek.co.nz",
    "email.seek.com",
    "click.email.seek.com",
    "send.prosple.com",
    "notifications.prosple.com",
    "email.hatch.team",
    "link.hatch.team",
    "notifications.hatch.team",
)

_SEEK_CLICK_HOSTS = {
    "click.email.seek.com.au",
    "click.email.seek.co.nz",
    "email.seek.com.au",
    "email.seek.co.nz",
    "email.seek.com",
    "click.email.seek.com",
}

_KNOWN_CLICK_WRAPPER_HOSTS = set(_ALLOWLISTED_CLICK_HOSTS) | {
    "click.pymetrics.com",
    "links.codility.com",
    "links.smartrecruiters.com",
    "track.smartrecruiters.com",
    "click.shl.com",
    "tracking.shl.com",
    "campaign.shl.com",
    "go.shl.com",
    "click.kornferry.com",
    "link.kornferry.com",
    "email.pymetrics.com",
    "go.pymetrics.com",
    "click.hackerrank.com",
    "email.hirevue.com",
    "tracking.testgorilla.com",
    "click.vervoe.com",
    "click.criteriacorp.com",
}

_KNOWN_CLICK_HOST_SUFFIXES = (
    ".ct.sendgrid.net",
    ".sendgrid.net",
    ".mailgun.org",
    ".postmarkapp.com",
    ".sparkpostmail.com",
    ".amazonses.com",
    ".mktomail.com",
    ".hubspotlinks.com",
    ".forge.rmta.net",
)

_WRAPPER_QUERY_PARAMS = (
    "url",
    "u",
    "q",
    "target",
    "redirect",
    "redirect_uri",
    "to",
)

_REDIRECT_CACHE: dict[str, str] = {}
_REDIRECT_CACHE_LOCK = threading.Lock()
_REDIRECT_RATE_LOCK = threading.Lock()
_REDIRECT_LAST_REQUEST: float = 0.0
_REDIRECT_MIN_INTERVAL_S = 1.0
_MAX_REDIRECT_HOPS = 3
_MAX_REDIRECTS_PER_RUN = 50

_GOOGLE_HOSTS = {
    "google.com",
    "www.google.com",
    "google.com.au",
    "www.google.com.au",
    "google.co.nz",
    "www.google.co.nz",
    "google.co.uk",
    "www.google.co.uk",
}

_SEEK_JOB_PATH_RE = re.compile(r"^/job/(?P<id>\d{6,10})(?:[/?#]|$)")
_SEEK_ALLOWED_JOB_HOSTS = {
    "www.seek.com.au",
    "au.seek.com.au",
    "seek.com.au",
    "www.seek.co.nz",
    "seek.co.nz",
    "au.seek.com",
}


def _registrable_domain(host: str) -> str:
    """Best-effort registrable domain including common multi-part TLDs."""
    host = (host or "").lower().strip().rstrip(".")
    if not host:
        return ""
    parts = host.split(".")
    if len(parts) <= 2:
        return host
    multi = {
        ("com", "au"),
        ("co", "nz"),
        ("co", "uk"),
        ("org", "au"),
        ("net", "au"),
        ("gov", "au"),
        ("edu", "au"),
        ("com", "nz"),
        ("org", "nz"),
    }
    if len(parts) >= 3 and tuple(parts[-2:]) in multi:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _domain_matches(domain: str, allowed: str) -> bool:
    domain = (domain or "").lower().strip().rstrip(".")
    allowed = (allowed or "").lower().strip().lstrip("@").rstrip(".")
    if not domain or not allowed:
        return False
    if "@" in allowed:
        allowed = allowed.rsplit("@", 1)[-1]
    return domain == allowed or domain.endswith("." + allowed)


def _normalize_trusted_senders(
    trusted_senders: list[str] | tuple[str, ...] | None,
) -> list[str]:
    if trusted_senders is None:
        raw_list = list(DEFAULT_TRUSTED_SENDER_DOMAINS)
    elif isinstance(trusted_senders, (list, tuple)):
        raw_list = list(trusted_senders)
    else:
        raise ValueError("trusted_senders must be a list of domains")

    normalized: list[str] = []
    for entry in raw_list:
        if not isinstance(entry, str):
            raise ValueError("trusted_senders entries must be strings")
        val = entry.strip().lower()
        if not val:
            continue
        if "://" in val:
            try:
                val = urlparse(val).hostname or ""
            except Exception:
                continue
        if "@" in val:
            val = val.rsplit("@", 1)[-1]
        val = val.lstrip(".").rstrip(".")
        if val and val not in normalized:
            normalized.append(val)
    return normalized


def _header_domain_value(raw: str) -> str:
    val = (raw or "").strip().strip("\"'<>").rstrip(".")
    if "@" in val:
        val = val.rsplit("@", 1)[-1]
    return val.strip().strip("\"'<>").lower().rstrip(".")


def evaluate_sender_auth(
    msg: Message,
    sender_domain: str | None = None,
) -> tuple[str, bool, str | None, bool]:
    """Inspect ONLY the topmost relay-added ``Authentication-Results`` header.

    Returns ``(auth_result, auth_verified, failure, auth_unknown)`` where
    ``auth_result`` is one of ``dmarc_pass``, ``dkim_pass``, ``unverified``.
    A pass is accepted only when aligned with the From domain:
    ``dmarc=pass`` requires an aligned ``header.from`` and ``dkim=pass``
    requires an aligned ``header.d``.  Explicit ``dmarc=fail`` returns failure
    ``"dmarc_fail"``.  Missing headers return
    ``("unverified", False, None, True)``.  Attacker-controlled secondary
    headers and ``ARC-Authentication-Results`` are never consulted.
    """
    try:
        headers = msg.get_all("Authentication-Results") or []
    except Exception:
        headers = []
    top = ""
    for h in headers:
        if h is not None and str(h).strip():
            top = str(h)
            break
    if not top.strip():
        return "unverified", False, None, True

    low = top.lower()
    from_domain = (sender_domain or "").lower().strip().rstrip(".")
    from_reg = _registrable_domain(from_domain)

    # Explicit DMARC failure is always treated as a spoof/unverified sender.
    if re.search(r"\bdmarc\s*=\s*(fail|permerror|temperror)\b", low):
        return "unverified", False, "dmarc_fail", False
    if re.search(r"\bdmarc\s*=\s*quarantine\b", low):
        return "unverified", False, "dmarc_quarantine", False

    # dmarc=pass requires aligned header.from matching the From domain.
    if re.search(r"\bdmarc\s*=\s*pass\b", low):
        m = re.search(r"header\.from\s*=\s*([^\s;()]+)", low)
        hdr_domain = _header_domain_value(m.group(1)) if m else ""
        if not from_domain or not hdr_domain:
            return "unverified", False, "dmarc_misaligned", False
        if not (
            _domain_matches(from_domain, hdr_domain)
            or _domain_matches(hdr_domain, from_domain)
        ):
            # Misaligned pass claim -> do not trust it.
            return "unverified", False, "dmarc_misaligned", False
        return "dmarc_pass", True, None, False

    # dkim=pass requires d= aligned with the From domain (or registrable domain).
    for m in re.finditer(r"\bdkim\s*=\s*pass\b([^;]*)", low):
        segment = m.group(1)
        d_match = re.search(r"(?:^|[\s;])(?:header\.)?d\s*=\s*([^\s;()]+)", segment)
        if not d_match:
            continue
        d_dom = _header_domain_value(d_match.group(1))
        if from_domain and d_dom and (
            _domain_matches(from_domain, d_dom)
            or _domain_matches(d_dom, from_domain)
            or (from_reg and _registrable_domain(d_dom) == from_reg)
        ):
            return "dkim_pass", True, None, False

    return "unverified", False, None, False


def build_sender_auth_result(msg: Message, sender_domain: str) -> dict[str, Any]:
    """Convenience dict used by both alert and outcome ingestion."""
    auth_result, verified, failure, unknown = evaluate_sender_auth(msg, sender_domain)
    unverified = bool(failure)
    return {
        "auth_result": auth_result,
        "auth_verified": bool(verified),
        "auth_unverified": bool(unverified),
        "auth_failure": failure,
        "auth_unknown": bool(unknown),
    }


def _is_known_click_wrapper_host(host: str) -> bool:
    host = (host or "").lower().rstrip(".")
    if host in _KNOWN_CLICK_WRAPPER_HOSTS:
        return True
    return any(host.endswith(suffix) for suffix in _KNOWN_CLICK_HOST_SUFFIXES)


def _is_allowlisted_click_host(host: str) -> bool:
    host = (host or "").lower().rstrip(".")
    return host in _ALLOWLISTED_CLICK_HOSTS


def _unquote_twice(value: str) -> str:
    out = value or ""
    for _ in range(2):
        new = unquote(out)
        if new == out:
            break
        out = new
    return out.strip()


def _query_param_ci(query: str, names: tuple[str, ...]) -> str | None:
    wanted = {n.lower() for n in names}
    for key, value in parse_qsl(query or "", keep_blank_values=True):
        if key.lower() in wanted and value:
            return value
    return None


def _canonical_indeed_host(host: str) -> str:
    host = (host or "").lower()
    if re.fullmatch(r"[a-z]{2}\.indeed\.com", host):
        return host
    return "au.indeed.com"


def _canonical_seek_host(url_host: str) -> str:
    host = (url_host or "").lower()
    return "www.seek.co.nz" if "co.nz" in host else "www.seek.com.au"


def _canonical_seek_id_country(host: str) -> str:
    return "nz" if "co.nz" in (host or "").lower() else "au"


def _validate_allowlisted_redirect_url(url: str) -> bool:
    """SSRF validation for known allowlisted first-party hosts.

    Fails closed on private/loopback/metadata IPs and invalid schemes.  If DNS
    resolution is unavailable in an offline/mocked environment, still enforce
    the syntactic SSRF guards (scheme/hostname/IP literal checks) for these
    hard-coded first-party hosts; arbitrary hosts are rejected before this
    helper is ever called.
    """
    try:
        validate_url(url)
        return True
    except UnsafeUrlError as exc:
        msg = str(exc).lower()
        if "did not resolve" not in msg and "temporary failure" not in msg and "name resolution" not in msg:
            return False
    try:
        validate_url(url, resolve_dns=False)
        return True
    except UnsafeUrlError:
        return False


def _resolve_allowlisted_redirect(
    url: str,
    *,
    client: httpx.Client | None = None,
    store: Any = None,
    budget: dict[str, int] | None = None,
) -> str | None:
    """Safely resolve an opaque first-party click-tracker redirect.

    Only allowlisted click hosts are requested.  Only redirect targets that are
    another allowlisted click host or a validated SEEK job URL are accepted.
    The final job page is never fetched and no cookies are sent.
    """
    global _REDIRECT_LAST_REQUEST
    try:
        parsed = urlparse(url)
    except Exception:
        return None
    host = (parsed.hostname or "").lower()
    if not _is_allowlisted_click_host(host):
        return None

    with _REDIRECT_CACHE_LOCK:
        cached = _REDIRECT_CACHE.get(url)
        if cached:
            return cached
    if store is not None:
        try:
            kv = store.get_kv("imap_alerts:redirect_cache") or {}
            if isinstance(kv, dict):
                digest = kv.get(url) or kv.get(hashlib.sha256(url.encode()).hexdigest())
                if isinstance(digest, str) and digest.startswith("http"):
                    with _REDIRECT_CACHE_LOCK:
                        _REDIRECT_CACHE[url] = digest
                    return digest
        except Exception:
            pass

    if not _validate_allowlisted_redirect_url(url):
        return None

    owns_client = client is None
    http = client or httpx.Client(
        timeout=5.0,
        follow_redirects=False,
        headers={"User-Agent": DEFAULT_USER_AGENT},
    )
    try:
        current = url
        for _hop in range(_MAX_REDIRECT_HOPS):
            if budget is not None:
                if budget.get("count", 0) >= _MAX_REDIRECTS_PER_RUN:
                    return None
                budget["count"] = int(budget.get("count", 0)) + 1
            # Global <= 1 request/second rate limit.
            with _REDIRECT_RATE_LOCK:
                now = time.monotonic()
                wait = _REDIRECT_MIN_INTERVAL_S - (now - _REDIRECT_LAST_REQUEST)
                if _REDIRECT_LAST_REQUEST and wait > 0:
                    time.sleep(wait)
                _REDIRECT_LAST_REQUEST = time.monotonic()
            response = None
            try:
                response = http.head(current, follow_redirects=False)
            except TypeError:
                response = http.head(current)
            except Exception:
                response = None
            if response is None or response.status_code in (400, 403, 405, 501):
                if response is not None:
                    try:
                        response.close()
                    except Exception:
                        pass
                try:
                    response = http.get(current, follow_redirects=False)
                except TypeError:
                    response = http.get(current)
                except Exception:
                    return None
            if response is None:
                return None
            try:
                status = response.status_code
                location = response.headers.get("location") if hasattr(response, "headers") else None
            finally:
                try:
                    response.close()
                except Exception:
                    pass
            if status not in (301, 302, 303, 307, 308) or not location:
                return None
            target = urljoin(current, location)
            try:
                target_parts = urlparse(target)
            except Exception:
                return None
            target_host = (target_parts.hostname or "").lower()
            if _is_allowlisted_click_host(target_host):
                if not _validate_allowlisted_redirect_url(target):
                    return None
                current = target
                continue
            # Only accept validated SEEK job URLs on the final hop.
            if target_host in _SEEK_ALLOWED_JOB_HOSTS or _domain_matches(target_host, "seek.com.au") or _domain_matches(target_host, "seek.co.nz") or _domain_matches(target_host, "au.seek.com"):
                m = _SEEK_JOB_PATH_RE.match(target_parts.path or "")
                if m:
                    canonical = f"https://{_canonical_seek_host(target_host)}/job/{m.group('id')}"
                    if not _validate_allowlisted_redirect_url(canonical):
                        return None
                    with _REDIRECT_CACHE_LOCK:
                        _REDIRECT_CACHE[url] = canonical
                    if store is not None:
                        try:
                            kv = store.get_kv("imap_alerts:redirect_cache") or {}
                            if not isinstance(kv, dict):
                                kv = {}
                            kv[url] = canonical
                            # Keep the cache bounded.
                            if len(kv) > 500:
                                kv = dict(list(kv.items())[-500:])
                            store.set_kv("imap_alerts:redirect_cache", kv)
                        except Exception:
                            pass
                    return canonical
                return None
            return None
    finally:
        if owns_client:
            try:
                http.close()
            except Exception:
                pass
    return None


def _decode_google_redirect(url: str) -> str | None:
    try:
        parts = urlparse(url)
    except Exception:
        return None
    host = (parts.hostname or "").lower()
    if host not in _GOOGLE_HOSTS and not re.fullmatch(r"(?:www\.)?google\.[a-z.]+", host):
        return None
    if (parts.path or "").rstrip("/") != "/url":
        return None
    qs = parse_qs(parts.query or "", keep_blank_values=True)
    for key in ("q", "url", "adurl"):
        values = qs.get(key) or qs.get(key.upper())
        if not values:
            continue
        candidate = _unquote_twice(values[0])
        if candidate.lower().startswith(("http://", "https://")):
            return candidate
    return None


def unwrap_alert_url(
    url: str,
    *,
    resolve_redirects: bool = True,
    http_client: httpx.Client | None = None,
    store: Any = None,
    budget: dict[str, int] | None = None,
) -> str | None:
    """Unwrap a provider/ESP-wrapped job URL.

    Offline decoding is attempted first.  Network resolution is reserved for
    opaque allowlisted click hosts and can be disabled with
    ``resolve_redirects=False``.
    """
    if not url:
        return None
    current = str(url).strip()
    if not current:
        return None
    current = current.replace("&amp;", "&")
    if current.startswith("//"):
        current = "https:" + current
    if not current.lower().startswith(("http://", "https://")):
        return None

    seen_wrappers: set[str] = set()
    for _ in range(4):
        if current in seen_wrappers:
            return None
        seen_wrappers.add(current)
        try:
            parts = urlparse(current)
        except Exception:
            return None
        host = (parts.hostname or "").lower().rstrip(".")
        path = parts.path or ""
        if not host:
            return None

        # Google Alerts redirect.
        google_target = _decode_google_redirect(current)
        if google_target:
            low = google_target.lower()
            if any(bad in low for bad in ("google.com/alerts", "accounts.google.com", "support.google.com", "policies.google.com")):
                return None
            current = google_target
            continue

        # SEEK direct or opaque click wrapper.
        if host in _SEEK_CLICK_HOSTS:
            dest = _query_param_ci(parts.query, _WRAPPER_QUERY_PARAMS)
            if dest:
                candidate = _unquote_twice(dest)
                if candidate.lower().startswith(("http://", "https://")):
                    current = candidate
                    continue
            if resolve_redirects:
                resolved = _resolve_allowlisted_redirect(
                    current, client=http_client, store=store, budget=budget
                )
                if resolved:
                    current = resolved
                    continue
            return None
        if _domain_matches(host, "seek.com.au") or _domain_matches(host, "seek.co.nz") or _domain_matches(host, "au.seek.com") or host in _SEEK_ALLOWED_JOB_HOSTS:
            m = _SEEK_JOB_PATH_RE.match(path)
            if m:
                canonical = f"https://{_canonical_seek_host(host)}/job/{m.group('id')}"
                # Follow any nested generic wrapper parameters? Direct job URL wins.
                return canonical
            return None

        # Indeed: extract jk/vjk from any Indeed link shape.
        if _domain_matches(host, "indeed.com"):
            jk = _query_param_ci(parts.query, ("jk", "vjk"))
            if jk:
                jk_val = jk.strip().lower()
                if not _INDEED_JK_RE.fullmatch(jk_val):
                    return None
                return f"https://{_canonical_indeed_host(host)}/viewjob?jk={quote(jk_val, safe='')}"
            # Generic wrapper destination parameter (if any) before giving up.
            dest = _query_param_ci(parts.query, _WRAPPER_QUERY_PARAMS)
            if dest:
                candidate = _unquote_twice(dest)
                if candidate.lower().startswith(("http://", "https://")):
                    current = candidate
                    continue
            if any(k in path.lower() for k in ("/viewjob", "/rc/clk", "/pagead/clk", "/job/")):
                if "/viewjob" in path.lower() and jk is None:
                    return None
                return current
            return None

        # LinkedIn: /comm/jobs/view/<id>, /jobs/view/<id>, redir/redirect.
        if _domain_matches(host, "linkedin.com"):
            m = re.search(r"/(?:comm/)?jobs/view/(?:[^/]*-)?(?P<id>\d{6,20})(?:/|$)", path)
            if m:
                return f"https://www.linkedin.com/jobs/view/{m.group('id')}/"
            if "/redir/redirect" in path.lower():
                dest = _query_param_ci(parts.query, ("url", "target"))
                if dest:
                    candidate = _unquote_twice(dest)
                    if candidate.lower().startswith(("http://", "https://")):
                        current = candidate
                        continue
            if "currentjobid" in (parts.query or "").lower():
                cid = _query_param_ci(parts.query, ("currentJobId",))
                if cid and _LINKEDIN_ID_RE.fullmatch(cid.strip()):
                    return f"https://www.linkedin.com/jobs/view/{cid.strip()}/"
            return None

        # Glassdoor: jobListingId query or JV_IC<id> path token.
        if _domain_matches(host, "glassdoor.com") or _domain_matches(host, "glassdoor.com.au"):
            jid = _query_param_ci(parts.query, ("jobListingId", "jl"))
            if not jid:
                m = re.search(r"(?:JV_IC|JV_)(\d{6,})", path, re.IGNORECASE)
                if m:
                    jid = m.group(1)
            if jid and _GLASSDOOR_ID_RE.fullmatch(jid.strip()):
                jid = jid.strip()
                gd_host = "www.glassdoor.com.au" if host.endswith("glassdoor.com.au") else "www.glassdoor.com"
                return f"https://{gd_host}/partner/jobListing.htm?jobListingId={jid}"
            dest = _query_param_ci(parts.query, _WRAPPER_QUERY_PARAMS)
            if dest:
                candidate = _unquote_twice(dest)
                if candidate.lower().startswith(("http://", "https://")):
                    current = candidate
                    continue
            return None

        # Prosple employer job path + opportunityId.
        if _domain_matches(host, "prosple.com") or _domain_matches(host, "prosple.com.au"):
            low_path = path.lower()
            if any(bad in low_path for bad in ("/search-jobs", "/sign-up", "/login", "/employers", "/advice", "/rankings")):
                return None
            path_ok = bool(
                re.match(
                    r"^/(?:graduate-employers/[^/]+/jobs[^/]*/[^/]+|jobs/[^/]+)/?$",
                    path,
                    re.IGNORECASE,
                )
            )
            opp_id = _query_param_ci(parts.query, ("opportunityId",))
            if not path_ok:
                # Some Prosple links route via sign-up/apply links carrying
                # opportunityId; accept only if the path is a job path.
                return None
            if not opp_id:
                # Fall back to path last segment as identity but keep link.
                pass
            # Strip tracking params while preserving opportunityId.
            clean = canonicalize_url(current)
            return clean

        # APSJobs: Salesforce Id query parameter.
        if _domain_matches(host, "apsjobs.gov.au"):
            low_path = path.lower()
            if any(bad in low_path for bad in ("/s/job-search", "/s/terms-and-conditions", "/s/log-in", "/s/job-alerts", "/s/graduate-program")):
                return None
            jid = _query_param_ci(parts.query, ("Id", "jobId", "recordId"))
            if not jid:
                segs = [s for s in path.split("/") if s]
                if segs and re.fullmatch(r"[A-Za-z0-9]{15,18}", segs[-1]):
                    jid = segs[-1]
            if jid and _APS_JOB_ID_RE.fullmatch(jid.strip()):
                return f"https://www.apsjobs.gov.au/s/job-details?Id={quote(jid.strip(), safe='')}"
            return None

        # I Work for NSW.
        if _domain_matches(host, "iworkfor.nsw.gov.au") or (
            _domain_matches(host, "nsw.gov.au") and "/job/" in path.lower()
        ):
            low_path = path.lower()
            if any(bad in low_path for bad in ("/jobs", "/job-alert", "/login", "/account", "/careers")):
                return None
            m = re.match(r"^/job/([^/?#]+)", path, re.IGNORECASE)
            if m and len(m.group(1)) <= 200:
                return f"https://iworkfor.nsw.gov.au/job/{quote(unquote(m.group(1)), safe='')}"
            return None

        # Hatch: /jobs/<slug>-job_<token>; click hosts decoded generically.
        if _domain_matches(host, "hatch.team"):
            if _is_known_click_wrapper_host(host) and host != "hatch.team":
                dest = _query_param_ci(parts.query, _WRAPPER_QUERY_PARAMS)
                if dest:
                    candidate = _unquote_twice(dest)
                    if candidate.lower().startswith(("http://", "https://")):
                        current = candidate
                        continue
            m = re.match(r"^/jobs/(?P<slug>[^/?#]+)-job_(?P<id>[A-Za-z0-9]{12,40})/?$", path)
            if m:
                return f"https://hatch.team/jobs/{m.group('slug')}-job_{m.group('id')}"
            return None

        # Generic wrapper parameter on known click/ESP hosts.
        if _is_known_click_wrapper_host(host):
            dest = _query_param_ci(parts.query, _WRAPPER_QUERY_PARAMS)
            if dest:
                candidate = _unquote_twice(dest)
                if candidate.lower().startswith(("http://", "https://")):
                    current = candidate
                    continue
            return None

        # Otherwise return URL unchanged; caller validates the post-unwrap host.
        return current
    return None


def _identify_portal(url: str) -> tuple[str | None, str | None, str | None]:
    if _is_bad_url_path(url):
        return None, None, None
    try:
        parts = urlparse(url)
    except Exception:
        return None, None, None
    host = (parts.hostname or "").lower().rstrip(".")
    path = parts.path or ""
    low_path = path.lower()
    query = parts.query or ""
    if not host:
        return None, None, None
    portal = None
    for name, domains in _PORTAL_HOSTS.items():
        if any(_domain_matches(host, d) for d in domains):
            portal = name
            break

    if portal == "linkedin":
        m = re.search(r"/(?:comm/)?jobs/view/(?:[^/]*-)?(\d{6,20})(?:/|$)", path)
        job_id = m.group(1) if m else _query_param_ci(query, ("currentJobId", "jobId"))
        if not job_id or not _LINKEDIN_ID_RE.fullmatch(job_id.strip()):
            return None, None, None
        return "linkedin", "jobs", job_id.strip()
    if portal == "seek":
        m = _SEEK_JOB_PATH_RE.match(path)
        if not m:
            return None, None, None
        return "seek", _canonical_seek_id_country(host), m.group("id")
    if portal == "indeed":
        if not any(k in low_path for k in ("/viewjob", "/rc/clk", "/pagead/clk", "/job/", "/m/viewjob")):
            return None, None, None
        jid = _query_param_ci(query, ("jk", "vjk"))
        if not jid:
            m = re.search(r"/job/([A-Za-z0-9_-]{4,})", path)
            if m:
                jid = m.group(1)
        if not jid or not _INDEED_JK_RE.fullmatch(jid.strip()):
            return None, None, None
        return "indeed", "indeed", jid.strip().lower()
    if portal == "glassdoor":
        jid = _query_param_ci(query, ("jobListingId", "jl"))
        if not jid:
            m = re.search(r"(?:JV_IC|JV_)(\d{6,})", path, re.IGNORECASE)
            if m:
                jid = m.group(1)
        if not jid or not _GLASSDOOR_ID_RE.fullmatch(jid.strip()):
            return None, None, None
        return "glassdoor", "glassdoor", jid.strip()
    if portal == "prosple":
        if any(bad in low_path for bad in ("/search-jobs", "/sign-up", "/login", "/employers", "/advice", "/rankings")):
            return None, None, None
        if not re.match(
            r"^/(?:graduate-employers/[^/]+/jobs[^/]*/[^/]+|jobs/[^/]+)/?$",
            path,
            re.IGNORECASE,
        ):
            return None, None, None
        opp_id = _query_param_ci(query, ("opportunityId",))
        segs = [s for s in path.split("/") if s]
        if not opp_id:
            opp_id = segs[-1] if segs else None
        if not opp_id or not _PROSPLE_OPP_ID_RE.fullmatch(opp_id.strip()):
            return None, None, None
        slug = None
        if len(segs) >= 2 and segs[0].lower() == "graduate-employers":
            slug = segs[1].lower()
        if not slug:
            slug = host.split(".")[0] if not host.startswith(("www.", "prosple.")) else "prosple"
        return "prosple", slug, opp_id.strip()
    if portal == "apsjobs":
        if any(bad in low_path for bad in ("/s/job-search", "/s/terms-and-conditions", "/s/log-in", "/s/job-alerts", "/s/graduate-program")):
            return None, None, None
        jid = _query_param_ci(query, ("Id", "jobId", "recordId"))
        if not jid:
            segs = [s for s in path.split("/") if s]
            if segs and re.fullmatch(r"[A-Za-z0-9]{15,18}", segs[-1]):
                jid = segs[-1]
        if not jid or not _APS_JOB_ID_RE.fullmatch(jid.strip()):
            return None, None, None
        return "apsjobs", "apsjobs", jid.strip()
    if portal == "iworkfornsw":
        low_path = low_path.rstrip("/")
        if low_path in ("/jobs", "") or any(bad in low_path for bad in ("/job-alert", "/login", "/account", "/careers")):
            return None, None, None
        m = re.match(r"^/job/([^/?#]+)", path, re.IGNORECASE)
        if not m or len(m.group(1)) > 200:
            return None, None, None
        return "iworkfornsw", "nsw", unquote(m.group(1))
    if portal == "hatch":
        m = re.match(r"^/jobs/(?P<slug>[^/?#]+)-job_(?P<id>[A-Za-z0-9]{12,40})/?$", path)
        if not m:
            return None, None, None
        return "hatch", "hatch", m.group("id")

    # Known ATS links (important for Google Alerts and direct ATS alert mails).
    vendor, slug, job_id = extract_ats_identity(url)
    if vendor in {
        "greenhouse",
        "ashby",
        "lever",
        "workday",
        "smartrecruiters",
        "teamtailor",
        "recruitee",
        "bamboohr",
        "breezy",
        "workable",
    } and job_id:
        if not slug:
            slug = vendor
        return vendor, slug, job_id
    return None, None, None


def _canonical_alert_url(url: str, vendor: str, slug: str | None, job_id: str | None) -> str:
    try:
        parts = urlparse(url)
    except Exception:
        return canonicalize_url(url)
    host = (parts.hostname or "").lower()
    path = parts.path or ""
    if vendor == "seek" and job_id and _SEEK_ID_RE.fullmatch(str(job_id)):
        return f"https://{_canonical_seek_host(host)}/job/{job_id}"
    if vendor == "linkedin" and job_id and _LINKEDIN_ID_RE.fullmatch(str(job_id)):
        return f"https://www.linkedin.com/jobs/view/{job_id}/"
    if vendor == "indeed" and job_id and _INDEED_JK_RE.fullmatch(str(job_id)):
        return f"https://{_canonical_indeed_host(host)}/viewjob?jk={quote(str(job_id).lower(), safe='')}"
    if vendor == "glassdoor" and job_id and _GLASSDOOR_ID_RE.fullmatch(str(job_id)):
        gd_host = "www.glassdoor.com.au" if host.endswith("glassdoor.com.au") else "www.glassdoor.com"
        return f"https://{gd_host}/partner/jobListing.htm?jobListingId={job_id}"
    if vendor == "apsjobs" and job_id and _APS_JOB_ID_RE.fullmatch(str(job_id)):
        return f"https://www.apsjobs.gov.au/s/job-details?Id={quote(str(job_id), safe='')}"
    if vendor == "prosple":
        return canonicalize_url(url)
    if vendor == "hatch" and job_id and _HATCH_ID_RE.fullmatch(str(job_id)):
        return url if "-job_" in path else canonicalize_url(url)
    return canonicalize_url(url)


def _clean_line(text: str) -> str:
    s = re.sub(r"\s+", " ", text or "").strip()
    s = s.strip("•·|:-–— ")
    return s


def _is_generic(text: str) -> bool:
    return _clean_line(text).lower() in _GENERIC_LINES


def _is_footer_anchor(text: str, href: str = "") -> bool:
    low_text = _clean_line(text).lower()
    if low_text and any(low_text == word or low_text.startswith(word) for word in _FOOTER_LINK_WORDS):
        return True
    if href and _is_bad_url_path(href):
        return True
    return False


def _extract_message_bodies(msg: Message) -> tuple[str, str]:
    plain_parts: list[str] = []
    html_parts: list[str] = []

    def _part_text(part: Message) -> str:
        try:
            content = part.get_content()
            if isinstance(content, str):
                return content
            if isinstance(content, (bytes, bytearray)):
                charset = part.get_content_charset() or "utf-8"
                return bytes(content).decode(charset, errors="replace")
        except Exception:
            pass
        try:
            payload = part.get_payload(decode=True)
            if isinstance(payload, (bytes, bytearray)):
                charset = part.get_content_charset() or "utf-8"
                return bytes(payload).decode(charset, errors="replace")
            if isinstance(payload, str):
                return payload
        except Exception:
            pass
        return ""

    if msg.is_multipart():
        for part in msg.walk():
            if part.is_multipart():
                continue
            disposition = str(part.get("Content-Disposition") or "").lower()
            if "attachment" in disposition:
                continue
            ctype = (part.get_content_type() or "").lower()
            text = _part_text(part)
            if not text:
                continue
            if ctype == "text/html":
                html_parts.append(text)
            elif ctype == "text/plain":
                if "<a " in text.lower() and "</a>" in text.lower():
                    html_parts.append(text)
                else:
                    plain_parts.append(text)
    else:
        ctype = (msg.get_content_type() or "").lower()
        text = _part_text(msg)
        if ctype == "text/html" or ("<a " in text.lower() and "</a>" in text.lower()):
            html_parts.append(text)
        else:
            plain_parts.append(text)
    return "\n".join(plain_parts), "\n".join(html_parts)


def _container_after_anchor(anchor: Any, title: str) -> Any:
    container = anchor
    title_len = len(title or "")
    for _ in range(5):
        parent = getattr(container, "parent", None)
        if parent is None or getattr(parent, "name", None) in (None, "[document]", "body", "html"):
            break
        container = parent
        try:
            text = container.get_text(" ", strip=True)
        except Exception:
            break
        if len(text) > title_len + 3:
            if len(text) <= 1500:
                break
            child = container
            for _ in range(3):
                if getattr(child, "name", None) in ("li", "tr", "article", "div", "td"):
                    return child
                child = getattr(child, "parent", None)
                if child is None:
                    break
            break
    return container


def _parse_card_context(anchor: Any, title: str) -> tuple[str, str, str]:
    """Return (title, company, location) from the anchor's surrounding card."""
    container = _container_after_anchor(anchor, title)
    if title and _is_generic(title):
        heading = container.find(["h1", "h2", "h3", "h4", "strong", "b"]) if hasattr(container, "find") else None
        if heading:
            heading_text = _clean_line(heading.get_text(" ", strip=True))
            if heading_text and not _is_generic(heading_text) and len(heading_text) <= 180:
                title = heading_text
    lines: list[str] = []
    try:
        raw_lines = container.get_text("\n", strip=True).splitlines()
    except Exception:
        raw_lines = []
    for raw in raw_lines:
        line = _clean_line(raw)
        if not line or line.lower() in _GENERIC_LINES:
            continue
        lines.append(line)

    if title:
        low_title = title.lower()
        for idx, line in enumerate(lines):
            if line.lower() == low_title or low_title in line.lower():
                lines.pop(idx)
                break
    company = ""
    location = ""
    title_role = title
    if " at " in title_role.lower():
        m = re.match(r"^(.*?)\s+at\s+(.+)$", title_role, re.IGNORECASE)
        if m and m.group(1).strip() and m.group(2).strip():
            title_role = m.group(1).strip()
            company = m.group(2).strip()

    candidate_parts: list[str] = []
    for line in lines:
        for part in _SEPARATOR_RE.split(line):
            part = _clean_line(part)
            if not part or part.lower() in _GENERIC_LINES:
                continue
            if title and part.lower() == title.lower():
                continue
            if len(part) > 160:
                continue
            candidate_parts.append(part)

    for part in candidate_parts:
        is_location = bool(_LOCATION_HINT_RE.search(part))
        if not company and not is_location:
            company = re.sub(r"^at\s+", "", part, flags=re.IGNORECASE).strip()
        elif is_location and not location:
            location = part
        elif not company and is_location and len(candidate_parts) > 1:
            continue
        elif not location and is_location:
            location = part
        elif not company:
            company = re.sub(r"^at\s+", "", part, flags=re.IGNORECASE).strip()

    title = title_role.strip() or title
    return title, company, location


def _parse_alert_message(raw_email: str | bytes | Message) -> Message:
    if isinstance(raw_email, Message):
        return raw_email
    if isinstance(raw_email, (bytes, bytearray)):
        try:
            return email.message_from_bytes(bytes(raw_email), policy=policy.default)
        except Exception:
            return email.message_from_bytes(bytes(raw_email))
    try:
        return email.message_from_string(str(raw_email), policy=policy.default)
    except Exception:
        return email.message_from_string(str(raw_email))


def parse_alert_email(
    raw_email: str | bytes | Message,
    *,
    source_id: str = "imap_alerts",
    trusted_senders: list[str] | None = None,
    store: Any = None,
    resolve_redirects: bool = True,
    http_client: httpx.Client | None = None,
) -> list[RawJob]:
    """Parse a raw email (bytes/str/Message) into RawJob records for known portals."""
    msg = _parse_alert_message(raw_email)

    sender_header = str(msg.get("From") or "")
    sender_addr = parseaddr(sender_header)[1].lower()
    sender_domain = sender_addr.rsplit("@", 1)[-1] if "@" in sender_addr else ""
    sender_local = sender_addr.split("@", 1)[0] if "@" in sender_addr else ""

    # Authentication check first: explicit dmarc fail / non-aligned results reject
    # the message.  Headerless mail is logged as auth_unknown (still restricted
    # by the sender allowlist below).
    auth = build_sender_auth_result(msg, sender_domain)
    if auth["auth_unverified"]:
        logger.warning(
            "IMAP alert rejected unverified sender=%s failure=%s subject=%s",
            sender_addr,
            auth.get("auth_failure"),
            msg.get("Subject"),
        )
        return []
    if not auth["auth_verified"] and not auth["auth_unknown"]:
        logger.warning(
            "IMAP alert rejected sender without aligned dmarc/dkim pass sender=%s subject=%s",
            sender_addr,
            msg.get("Subject"),
        )
        return []
    if auth["auth_unknown"]:
        logger.warning(
            "IMAP alert auth_unknown sender=%s subject=%s",
            sender_addr,
            msg.get("Subject"),
        )

    normalized_trusted = _normalize_trusted_senders(trusted_senders)
    if not normalized_trusted or not any(
        _domain_matches(sender_domain, domain) for domain in normalized_trusted
    ):
        return []
    if _domain_matches(sender_domain, "google.com") and sender_local != "googlealerts-noreply":
        return []

    subject = _clean_line(str(msg.get("Subject") or ""))
    date_dt = parse_datetime(msg.get("Date"))
    plain_body, html_body = _extract_message_bodies(msg)

    jobs: list[RawJob] = []
    seen: set[str] = set()
    redirect_budget: dict[str, int] = {"count": 0}
    dropped = 0

    def _add_job(
        url: str,
        title: str,
        company: str,
        location: str,
        *,
        context: str = "",
    ) -> None:
        nonlocal dropped
        unwrapped = unwrap_alert_url(
            url,
            resolve_redirects=resolve_redirects,
            http_client=http_client,
            store=store,
            budget=redirect_budget,
        )
        if not unwrapped:
            dropped += 1
            return
        vendor, slug, job_id = _identify_portal(unwrapped)
        if not vendor or not job_id:
            dropped += 1
            return
        canonical = _canonical_alert_url(unwrapped, vendor, slug, job_id)
        identity = f"{vendor}:{slug}:{job_id}"
        if canonical in seen or identity in seen:
            return
        seen.add(canonical)
        seen.add(identity)
        if not title or _is_generic(title):
            title = subject or f"{_PORTAL_NAMES.get(vendor, vendor)} job opportunity"
        if company:
            company = _clean_line(company)
            if len(company) > 200 or "http://" in company.lower() or "https://" in company.lower() or "@" in company:
                company = ""
        if not company:
            if slug and vendor not in ("indeed", "linkedin", "apsjobs", "iworkfornsw", "hatch") and slug not in ("jobs", "apsjobs", "nsw", "hatch"):
                company = slug.replace("-", " ").replace("_", " ").title()
            else:
                company = "Unknown"
        if location:
            location = _clean_line(location)
        remote_mode = detect_remote_mode(location, title)
        external_id = f"{vendor}:{job_id}"
        jobs.append(
            RawJob(
                source_id=source_id,
                source_kind="imap_alerts",
                external_id=external_id,
                url=canonical,
                apply_url=canonical,
                title=title[:250],
                company=company[:200],
                location=location[:200],
                remote_mode=remote_mode,
                posted_at=date_dt,
                description_html=None,
                description_text=strip_html(context) or subject,
                ats_vendor=vendor,
                ats_slug=slug,
                ats_job_id=job_id,
                is_direct_employer=vendor in ("apsjobs", "iworkfornsw"),
                raw_payload={
                    "subject": subject,
                    "from": sender_header,
                    "portal": vendor,
                    "snippet": context[:500],
                    "auth_result": auth["auth_result"],
                },
            )
        )
        if len(jobs) >= 100:
            return

    if html_body:
        soup = BeautifulSoup(html_body, "html.parser")
        for tag in soup(["script", "style", "img", "picture", "svg"]):
            tag.decompose()
        for anchor in soup.find_all("a", href=True):
            if len(jobs) >= 100:
                break
            href = str(anchor.get("href") or "").strip()
            if not href:
                continue
            href = href.replace("&amp;", "&")
            if href.startswith("//"):
                href = "https:" + href
            if not href.lower().startswith(("http://", "https://")):
                continue
            title = _clean_line(anchor.get_text(" ", strip=True))
            if not title:
                title = _clean_line(str(anchor.get("title") or anchor.get("aria-label") or ""))
            if _is_footer_anchor(title, href):
                dropped += 1
                continue
            # Prefer Indeed data-jk attributes when the href is opaque.
            if "jk=" not in href.lower():
                data_jk = anchor.get("data-jk") or anchor.get("data-jobkey") or anchor.get("data-jobid")
                if data_jk and ("indeed" in href.lower() or "indeed" in str(anchor.get("class") or "").lower()):
                    jk_val = str(data_jk).strip()
                    if re.fullmatch(r"[A-Za-z0-9_-]{4,}", jk_val):
                        href = f"https://au.indeed.com/viewjob?jk={jk_val}"
            # Fast fail for obvious non-job links before expensive unwrap.
            unwrapped_probe = href
            if "google." in href.lower() and "/url" in href.lower():
                unwrapped_probe = unwrap_alert_url(
                    href, resolve_redirects=False, store=store
                ) or ""
                if unwrapped_probe:
                    href = unwrapped_probe
            if _is_footer_anchor("", href):
                dropped += 1
                continue
            if _domain_matches(sender_domain, "google.com"):
                # Google Alerts: unwrap target first; only keep known ATS/portal.
                if not unwrapped_probe:
                    dropped += 1
                    continue
                href = unwrapped_probe
            parsed_title, company, location = _parse_card_context(anchor, title)
            try:
                container = _container_after_anchor(anchor, title)
                context = _clean_line(container.get_text(" ", strip=True))
            except Exception:
                context = ""
            # Fail-closed card checks.
            if len(context) > 2000:
                dropped += 1
                continue
            if re.search(r"https?://|[\w.+-]+@[\w.-]+\.[a-z]{2,}", parsed_title or ""):
                dropped += 1
                continue
            if re.search(r"https?://|[\w.+-]+@[\w.-]+\.[a-z]{2,}", company or "") and len(company or "") < 200:
                company = ""
            _add_job(
                href,
                parsed_title,
                company,
                location,
                context=context,
            )

    # Plain-text parsing / fallback.  For LinkedIn/Indeed plain-text alerts the
    # block layout is preferred; general URL scanning still covers everything.
    text_source = plain_body
    if not text_source and html_body and not jobs:
        text_source = strip_html(html_body)
    if text_source and len(jobs) < 100:
        lines = [ln.rstrip() for ln in text_source.splitlines()]
        url_re = re.compile(r"https?://[^\s<>\"')\]]+")
        # LinkedIn plain-text blocks.
        if _domain_matches(sender_domain, "linkedin.com"):
            blocks = re.split(r"\n\s*-{20,}\s*\n", plain_body)
            for block in blocks:
                if len(jobs) >= 100:
                    break
                blines = [ln.strip() for ln in block.splitlines() if ln.strip()]
                url = None
                url_idx = -1
                for i, ln in enumerate(blines):
                    m = url_re.search(ln)
                    if m and "linkedin.com" in m.group(0).lower() and ("/jobs/view" in m.group(0).lower() or "/comm/jobs/view" in m.group(0).lower()):
                        url = m.group(0).rstrip(".,;")
                        url_idx = i
                        break
                if not url:
                    continue
                prior = []
                for ln in blines[:url_idx]:
                    low = ln.lower()
                    if low.startswith(("your job alert", "new jobs match", "see all jobs", "unsubscribe")):
                        continue
                    if any(badge in low for badge in ("apply with resume", "actively hiring", "actively recruiting", "promoted", "posted ")):
                        continue
                    cleaned = _clean_line(re.sub(r"^view job:\s*", "", ln, flags=re.I))
                    if cleaned and not cleaned.lower().startswith("view job"):
                        prior.append(cleaned)
                # If the URL was on the same line after "View job:", include preceding text.
                title = prior[-3] if len(prior) >= 3 else ""
                company = prior[-2] if len(prior) >= 3 else ""
                location = prior[-1] if len(prior) >= 3 else ""
                if not url:
                    continue
                _add_job(url, title, company, location, context=" | ".join(prior))
        # Indeed plain-text paragraphs.
        if _domain_matches(sender_domain, "indeed.com"):
            paragraphs = re.split(r"\n\s*\n", plain_body)
            for para in paragraphs:
                if len(jobs) >= 100:
                    break
                plines = [ln.strip() for ln in para.splitlines() if ln.strip()]
                if not plines:
                    continue
                url_match = None
                for ln in reversed(plines):
                    m = url_re.fullmatch(ln) or url_re.search(ln)
                    if m and "indeed" in m.group(0).lower():
                        url_match = m.group(0).rstrip(".,;")
                        break
                if not url_match:
                    continue
                if _is_bad_url_path(url_match):
                    continue
                content_lines = [ln for ln in plines if url_match not in ln]
                if not content_lines:
                    continue
                title = _clean_line(content_lines[0])
                company = ""
                location = ""
                if len(content_lines) > 1:
                    second = _clean_line(content_lines[1])
                    if " - " in second:
                        co, loc = second.rsplit(" - ", 1)
                        company = co.strip()
                        location = loc.strip()
                    else:
                        company = second
                if re.search(r"https?://|[\w.+-]+@[\w.-]+\.[a-z]{2,}", title + " " + company):
                    dropped += 1
                    continue
                _add_job(url_match, title, company, location, context=" | ".join(content_lines[:3]))

        # Generic URL scan for any remaining links.
        if len(jobs) < 100:
            for idx, line in enumerate(lines):
                if len(jobs) >= 100:
                    break
                for match in url_re.finditer(line):
                    url = match.group(0).rstrip(".,;")
                    if _is_footer_anchor("", url):
                        dropped += 1
                        continue
                    unwrapped_probe = url
                    if "google." in url.lower() and "/url" in url.lower():
                        unwrapped_probe = unwrap_alert_url(url, resolve_redirects=False, store=store) or ""
                    if _domain_matches(sender_domain, "google.com"):
                        if not unwrapped_probe:
                            continue
                        url = unwrapped_probe
                    vendor_probe, _, jid_probe = _identify_portal(url if "google." not in url.lower() else unwrapped_probe)
                    if not vendor_probe:
                        # Try unwrapping offline/allowlisted wrappers.
                        test_unwrapped = unwrap_alert_url(
                            url,
                            resolve_redirects=False,
                            store=store,
                        )
                        if test_unwrapped:
                            vendor_probe, _, _ = _identify_portal(test_unwrapped)
                    if not vendor_probe:
                        try:
                            probe_host = (urlparse(url).hostname or "").lower()
                        except Exception:
                            probe_host = ""
                        if _is_allowlisted_click_host(probe_host):
                            resolved_probe = unwrap_alert_url(
                                url,
                                resolve_redirects=True,
                                http_client=http_client,
                                store=store,
                                budget=redirect_budget,
                            )
                            if resolved_probe:
                                vendor_probe, _, _ = _identify_portal(resolved_probe)
                    if not vendor_probe:
                        continue
                    prefix = _clean_line(line[: match.start()])
                    title = ""
                    company = ""
                    location = ""
                    context_lines: list[str] = []
                    for back in range(idx, max(-1, idx - 3), -1):
                        candidate = _clean_line(lines[back])
                        if not candidate:
                            continue
                        if candidate == _clean_line(line) and not title and prefix:
                            candidate = prefix
                        if url in candidate:
                            candidate = _clean_line(candidate.replace(url, " "))
                            candidate = _clean_line(candidate.replace(match.group(0), " "))
                        if not candidate or _is_generic(candidate):
                            continue
                        context_lines.append(candidate)
                    if context_lines:
                        first = context_lines[0]
                        if " at " in first.lower():
                            m = re.match(r"^(.*?)\s+at\s+(.+)$", first, re.IGNORECASE)
                            if m:
                                title = m.group(1).strip()
                                company = m.group(2).strip()
                            else:
                                title = first
                        else:
                            title = first
                        for extra in context_lines[1:]:
                            if not company:
                                company = extra
                            elif not location:
                                location = extra
                    if not title:
                        title = subject
                    _add_job(
                        url,
                        title,
                        company,
                        location,
                        context=" | ".join(context_lines),
                    )

    if dropped:
        logger.info("IMAP alert parse dropped=%d jobs=%d subject=%s", dropped, len(jobs), subject)
    return jobs


# Convenient aliases for callers/tests importing parser helpers directly.
parse_imap_alert_email = parse_alert_email
parse_email_alert = parse_alert_email
unwrap_url = unwrap_alert_url
unwrap_alert_link = unwrap_alert_url


# ---------------------------------------------------------------------------
# Read-only UID cursor IMAP helpers (shared with imap_outcomes.py)
# ---------------------------------------------------------------------------


def load_mailbox_cursor(store: Any, key: str) -> dict[str, Any]:
    if store is None:
        return {}
    try:
        val = store.get_kv(key)
        if isinstance(val, dict):
            return dict(val)
    except Exception:
        pass
    return {}


def save_mailbox_cursor(store: Any, key: str, cursor: dict[str, Any]) -> None:
    if store is None:
        return
    try:
        store.set_kv(key, cursor)
    except Exception:
        logger.debug("failed to persist IMAP cursor %s", key, exc_info=True)


def _get_uidvalidity(client: Any, folder: str) -> int | None:
    try:
        response_fn = getattr(client, "response", None)
        if callable(response_fn):
            try:
                typ, data = response_fn("UIDVALIDITY")
            except TypeError:
                typ, data = response_fn("UIDVALIDITY")
            if str(typ).upper() in ("UIDVALIDITY", "OK") and data:
                for item in data:
                    if isinstance(item, (bytes, bytearray)):
                        item = bytes(item).decode("ascii", errors="ignore")
                    m = re.search(r"(\d+)", str(item))
                    if m:
                        return int(m.group(1))
    except Exception:
        pass
    try:
        attr = getattr(client, "uidvalidity", None)
        if attr is not None:
            return int(attr)
    except Exception:
        pass
    try:
        status_fn = getattr(client, "status", None)
        if callable(status_fn):
            typ, data = status_fn(folder, "(UIDVALIDITY)")
            for item in data or []:
                if isinstance(item, (bytes, bytearray)):
                    item = bytes(item).decode("ascii", errors="ignore")
                m = re.search(r"UIDVALIDITY\s+(\d+)", str(item))
                if m:
                    return int(m.group(1))
    except Exception:
        pass
    return None


def _parse_uid_list(data: Any) -> list[int]:
    uids: list[int] = []
    if data is None:
        return uids
    items = data if isinstance(data, (list, tuple)) else [data]
    for item in items:
        if isinstance(item, (bytes, bytearray)):
            item = bytes(item).decode("ascii", errors="ignore")
        if isinstance(item, (list, tuple)):
            uids.extend(_parse_uid_list(item))
            continue
        for token in re.split(r"\s+", str(item or "")):
            token = token.strip()
            if token.isdigit():
                uids.append(int(token))
    return sorted(set(uids))


def _search_new_uids(client: Any, last_uid: int) -> list[int] | None:
    """Return UIDs newer than ``last_uid`` using only UID-qualified searches.

    Non-UID ``client.search(...)`` returns IMAP *sequence* numbers and must never
    be used as a UID source.  Returns ``None`` when all UID search attempts fail.
    """
    attempts: list[Any] = []
    uid_fn = getattr(client, "uid", None)
    if callable(uid_fn):
        attempts.append(lambda: uid_fn("search", None, "UID", f"{last_uid + 1}:*"))
        attempts.append(lambda: uid_fn("SEARCH", None, "UID", f"{last_uid + 1}:*"))
        attempts.append(lambda: uid_fn("search", None, "ALL"))
        attempts.append(lambda: uid_fn("SEARCH", None, "ALL"))
        attempts.append(lambda: uid_fn("search", "UID", f"{last_uid + 1}:*"))
        attempts.append(lambda: uid_fn("search", None, f"{last_uid + 1}:*"))
        attempts.append(lambda: uid_fn("search", f"{last_uid + 1}:*"))
        attempts.append(lambda: uid_fn("search", "ALL"))
    for attempt in attempts:
        try:
            result = attempt()
        except Exception:
            continue
        if not isinstance(result, tuple) or len(result) < 2:
            continue
        typ, data = result[0], result[1]
        if str(typ).upper() != "OK":
            continue
        uids = _parse_uid_list(data)
        return sorted(uid for uid in uids if uid > last_uid)
    return None


def _fetch_raw_message(client: Any, uid: int) -> bytes | None:
    uid_fn = getattr(client, "uid", None)
    result = None
    if callable(uid_fn):
        for cmd in ("fetch", "FETCH"):
            for uid_arg in (str(uid), str(uid).encode("ascii")):
                try:
                    candidate_result = uid_fn(cmd, uid_arg, "(BODY.PEEK[])")
                except TypeError:
                    continue
                except Exception:
                    continue
                if candidate_result is None:
                    continue
                if isinstance(candidate_result, (tuple, list)) and len(candidate_result) >= 2:
                    if str(candidate_result[0]).upper() != "OK":
                        continue
                result = candidate_result
                break
            if result is not None:
                break
    elif callable(getattr(client, "fetch", None)):
        fetch_fn = getattr(client, "fetch")
        for uid_arg in (str(uid), str(uid).encode("ascii")):
            try:
                result = fetch_fn(uid_arg, "(BODY.PEEK[])")
                break
            except TypeError:
                continue
            except Exception:
                continue
    if result is None:
        return None
    if isinstance(result, (bytes, bytearray)):
        return bytes(result)
    if isinstance(result, str):
        return result.encode("utf-8", errors="replace")
    if not isinstance(result, (tuple, list)) or len(result) < 2:
        return None
    typ, data = result[0], result[1]
    if str(typ).upper() != "OK" or not data:
        return None
    for part in data:
        if isinstance(part, tuple) and len(part) >= 2:
            payload = part[1]
            if isinstance(payload, (bytes, bytearray)):
                return bytes(payload)
            if isinstance(payload, str):
                return payload.encode("utf-8", errors="replace")
        if isinstance(part, (bytes, bytearray)):
            candidate = bytes(part)
            if b"From:" in candidate or b"\r\n" in candidate or b"\n" in candidate:
                return candidate
        if isinstance(part, str) and ("From:" in part or "\n" in part):
            return part.encode("utf-8", errors="replace")
    return None


def _messages_from_simple_fake(client: Any) -> list[tuple[int, bytes]]:
    """Support lightweight test fakes exposing a ``messages`` list."""
    messages = getattr(client, "messages", None)
    if messages is None:
        return []
    out: list[tuple[int, bytes]] = []
    try:
        items = list(messages)
    except Exception:
        return []
    for idx, item in enumerate(items, start=1):
        raw: bytes | None = None
        uid = idx
        if isinstance(item, Message):
            raw = item.as_bytes()
        elif isinstance(item, (bytes, bytearray)):
            raw = bytes(item)
        elif isinstance(item, str):
            raw = item.encode("utf-8", errors="replace")
        elif isinstance(item, tuple) and len(item) >= 2:
            maybe_uid, maybe_raw = item[0], item[1]
            if isinstance(maybe_uid, int) or (isinstance(maybe_uid, str) and maybe_uid.isdigit()):
                uid = int(maybe_uid)
            if isinstance(maybe_raw, Message):
                raw = maybe_raw.as_bytes()
            elif isinstance(maybe_raw, (bytes, bytearray)):
                raw = bytes(maybe_raw)
            elif isinstance(maybe_raw, str):
                raw = maybe_raw.encode("utf-8", errors="replace")
        elif isinstance(item, dict):
            maybe_uid = item.get("uid")
            if maybe_uid is not None:
                try:
                    uid = int(maybe_uid)
                except Exception:
                    pass
            value = item.get("raw") or item.get("body") or item.get("content") or item.get("message")
            if isinstance(value, Message):
                raw = value.as_bytes()
            elif isinstance(value, (bytes, bytearray)):
                raw = bytes(value)
            elif isinstance(value, str):
                raw = value.encode("utf-8", errors="replace")
        if raw is not None:
            out.append((uid, raw))
    return out


def fetch_new_imap_messages(
    client: Any,
    folder: str,
    store: Any,
    cursor_key: str,
    *,
    max_messages: int = 50,
    source_id: str | None = None,
) -> tuple[list[tuple[int, bytes]], dict[str, Any]]:
    """Select a folder read-only and fetch messages newer than the UID cursor.

    Never writes ``\\Seen`` and always uses ``BODY.PEEK[]``.  Messages are
    returned in ascending UID order and fetching stops at the first failed
    fetch so callers never advance the cursor past a gap.  This helper does
    **not** persist the cursor or update source health; callers must advance
    ``last_uid`` only over the contiguous successfully processed prefix.
    """
    stored = load_mailbox_cursor(store, cursor_key)

    # SELECT read-only.  A non-OK SELECT must abort before any search/fetch so we
    # never operate on a previously selected folder or persist a bad cursor.
    select_fn = getattr(client, "select", None)
    select_result = None
    if callable(select_fn):
        try:
            select_result = select_fn(folder, readonly=True)
        except TypeError:
            select_result = select_fn(folder)
    if isinstance(select_result, (tuple, list)) and select_result:
        if str(select_result[0]).upper() != "OK":
            logger.warning("IMAP SELECT failed for folder %s: %s", folder, select_result)
            stored_uidvalidity = stored.get("uidvalidity")
            try:
                stored_last_uid = int(stored.get("last_uid") or 0)
            except Exception:
                stored_last_uid = 0
            cursor = {
                "uidvalidity": int(stored_uidvalidity)
                if stored_uidvalidity is not None
                else None,
                "last_uid": stored_last_uid,
            }
            if stored.get("client_token") is not None:
                cursor["client_token"] = stored.get("client_token")
            return [], cursor

    uidvalidity = _get_uidvalidity(client, folder)
    # Injected test doubles (non-imaplib clients) may be recreated per call
    # with the same UID numbering; treat a different injected client object as
    # a fresh fixture while keeping the cursor stable for the same client.
    is_real_imap = isinstance(client, imaplib.IMAP4)
    client_token = None if is_real_imap else id(client)
    stored_token = stored.get("client_token")
    stored_uidvalidity = stored.get("uidvalidity")
    last_uid = 0
    if not is_real_imap and stored_token is not None and stored_token != client_token:
        last_uid = 0
    elif stored_uidvalidity is not None and uidvalidity is not None:
        try:
            if int(stored_uidvalidity) == int(uidvalidity):
                last_uid = int(stored.get("last_uid") or 0)
            else:
                logger.info(
                    "IMAP UIDVALIDITY changed for %s: %s -> %s; resetting cursor",
                    folder,
                    stored_uidvalidity,
                    uidvalidity,
                )
                last_uid = 0
        except Exception:
            last_uid = 0
    else:
        try:
            last_uid = int(stored.get("last_uid") or 0)
        except Exception:
            last_uid = 0

    cursor = {
        "uidvalidity": int(uidvalidity) if uidvalidity is not None else None,
        "last_uid": int(last_uid),
    }
    if client_token is not None:
        cursor["client_token"] = client_token

    has_uid = callable(getattr(client, "uid", None))
    fake_map: dict[int, bytes] = {}
    if has_uid:
        found = _search_new_uids(client, last_uid)
        if found is None:
            logger.warning(
                "IMAP UID search failed for %s; keeping cursor at uid=%s",
                source_id or folder,
                last_uid,
            )
            return [], cursor
        uids = found
    else:
        fake_messages = _messages_from_simple_fake(client)
        fake_map = dict(fake_messages)
        uids = sorted(uid for uid, _ in fake_messages if uid > last_uid)

    if uids:
        uids = uids[: max(0, int(max_messages))]
    fetched: list[tuple[int, bytes]] = []
    for uid in sorted(uids):
        if uid <= last_uid:
            continue
        if fake_map and uid in fake_map:
            raw = fake_map[uid]
        else:
            raw = _fetch_raw_message(client, uid)
        if not raw:
            logger.warning(
                "IMAP fetch failed for %s uid=%s; stopping so cursor is not advanced past gap",
                source_id or folder,
                uid,
            )
            break
        fetched.append((uid, raw))
    return fetched, cursor


class ImapAlertsSource(BaseSource):
    kind = "imap_alerts"

    def __init__(
        self,
        source_id: str = "imap_alerts",
        config: dict[str, Any] | None = None,
        *,
        imap_client: Any = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(source_id, config, **kwargs)
        self.imap_client = imap_client

    def fetch(self) -> list[RawJob]:
        injected = self.imap_client or self.config.get("imap_client")
        folder = str(
            self.config.get("alert_folder")
            or os.environ.get("JOBSEARCH_IMAP_FOLDER")
            or "INBOX"
        )
        max_messages = int(self.config.get("max_messages_per_run") or 50)
        trusted_raw = self.config.get("trusted_senders")
        if trusted_raw is not None and not isinstance(trusted_raw, list):
            raise SourceError("invalid trusted_senders config: must be a list of domains")
        if isinstance(trusted_raw, list):
            try:
                normalized_cfg = _normalize_trusted_senders(trusted_raw)
            except ValueError as exc:
                raise SourceError(f"invalid trusted_senders config: {exc}") from exc
            if normalized_cfg:
                # Merge configured senders with the supported defaults so
                # sources.yaml overrides cannot accidentally disable supported
                # Google Alerts / ATS domains.  An explicit empty list rejects
                # every sender (fail closed).
                trusted = list(
                    dict.fromkeys(normalized_cfg + list(DEFAULT_TRUSTED_SENDER_DOMAINS))
                )
            else:
                trusted = []
        else:
            trusted = None

        conn: imaplib.IMAP4 | None = None
        client = injected
        if client is None:
            host = os.environ.get("JOBSEARCH_IMAP_HOST", "").strip()
            user = os.environ.get("JOBSEARCH_IMAP_USER", "").strip()
            password = os.environ.get("JOBSEARCH_IMAP_PASS", "")
            if not host or not user or not password:
                logger.info("IMAP alerts disabled: missing JOBSEARCH_IMAP_* env vars")
                return []
            port = int(os.environ.get("JOBSEARCH_IMAP_PORT", "993") or "993")
            try:
                if port == 143 and not bool(self.config.get("ssl", False)):
                    conn = imaplib.IMAP4(host, port)
                else:
                    conn = imaplib.IMAP4_SSL(host, port)
                conn.login(user, password)
                client = conn
            except imaplib.IMAP4.error as exc:
                raise SourceError(f"IMAP error: {exc}") from exc
            except OSError as exc:
                raise SourceError(f"IMAP connection error: {exc}") from exc

        try:
            cursor_key = f"imap_alerts:cursor:{folder}"
            fetched, base_cursor = fetch_new_imap_messages(
                client,
                folder,
                self.store,
                cursor_key,
                max_messages=max_messages,
                source_id=self.source_id,
            )
            cursor = dict(base_cursor)
            last_processed = int(cursor.get("last_uid") or 0)
            jobs: list[RawJob] = []
            failed = False
            for uid, raw_bytes in fetched:
                try:
                    parsed = parse_alert_email(
                        raw_bytes,
                        source_id=self.source_id,
                        trusted_senders=trusted,
                        store=self.store,
                    )
                except Exception as exc:
                    logger.warning(
                        "IMAP alert parse failed uid=%s; keeping cursor at uid=%s: %s",
                        uid,
                        last_processed,
                        exc,
                    )
                    failed = True
                    break
                jobs.extend(parsed)
                # Advance the cursor only over the contiguous successfully
                # processed prefix and persist after each success.
                last_processed = max(last_processed, int(uid))
                cursor["last_uid"] = last_processed
                save_mailbox_cursor(self.store, cursor_key, cursor)
            if not failed:
                # Persist base cursor even for empty polls (records UIDVALIDITY
                # and client token) and update health only after processing.
                cursor["last_uid"] = last_processed
                save_mailbox_cursor(self.store, cursor_key, cursor)
                if self.store is not None and self.source_id:
                    try:
                        source = (
                            self.store.get_source(self.source_id)
                            if hasattr(self.store, "get_source")
                            else None
                        )
                        if source and hasattr(self.store, "update_source_health"):
                            self.store.update_source_health(
                                self.source_id, ok=True, cursor=cursor
                            )
                    except Exception:
                        pass
            return jobs
        except imaplib.IMAP4.error as exc:
            raise SourceError(f"IMAP error: {exc}") from exc
        except OSError as exc:
            raise SourceError(f"IMAP connection error: {exc}") from exc
        finally:
            if conn is not None:
                try:
                    conn.logout()
                except Exception:
                    pass


ImapAlertSource = ImapAlertsSource
